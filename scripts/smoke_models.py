"""Smoke-test the model behind each pipeline role with one very short live
call -- step 3 of the model-swap runbook (docs/plans/2026-11-22-v1-plan.md
section 3.4).

    python scripts/smoke_models.py --role asr.batch
    python scripts/smoke_models.py --all

Each role is resolved through the model catalog exactly as the pipeline
resolves it (so PERCIVAL_MODELS_FILE / PERCIVAL_MODEL_ROLES apply), then:

  asr.batch     transcribes the first few seconds of the test fixture audio
  asr.realtime  streams the same seconds through a live realtime session
  llm.*         one tiny structured call through get_llm(role) with the
                registered smoke prompt (percival.llm.prompts.SMOKE_PROMPT);
                passes when the reply validates and echoes the word sent

and prints PASS/FAIL, latency and the estimated cost from the profile's
price; LLM roles also print the model that actually answered (a server-side
refusal fallback can differ from the profile's) and the token counts. THIS
SPENDS MONEY (fractions of a cent per role) and needs real provider keys
(OPENAI_API_KEY for ASR, ANTHROPIC_API_KEY for the default LLM roles). After
a pass, record the date in the profile's verified_live.

Exit codes: 0 every role run passed; 1 at least one role failed (a missing
API key is a failure with a readable line); 2 every failure was the provider
refusing for credits, billing or rate limits (HTTP 429/402) -- fund the
account, then re-run.
"""

import argparse
import asyncio
import io
import logging
import sys
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from openai import APIStatusError

from percival.aimodels import ModelCatalogError, resolve_asr, resolve_llm
from percival.aimodels.schema import ROLE_REQUIREMENTS, ASRProfile, ASRRole, LLMProfile, LLMRole
from percival.asr.models import TranscriptSegment
from percival.asr.registry import get_asr_batch, get_asr_realtime
from percival.llm import LLMProviderError, LLMRateLimitError, get_llm
from percival.llm.prompts import SMOKE_PROMPT, SmokeReply

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "es_sample_consultation.wav"
SMOKE_SECONDS = 3.0
SMOKE_LANGUAGE = "es"
SMOKE_LOCALE = "es-CL"
REALTIME_CHUNK_SECONDS = 0.2
SMOKE_WORD = "percival"
# Upstream statuses that mean "fund the account / wait", not "broken".
NO_CREDIT_STATUSES = frozenset({402, 429})

Status = Literal["PASS", "FAIL", "SKIP", "NO-CREDIT"]


@dataclass
class Outcome:
    role: str
    status: Status
    detail: str
    profile_key: str = ""
    latency_seconds: float | None = None
    cost_usd: float | None = None


def fixture_clip(seconds: float = SMOKE_SECONDS) -> tuple[bytes, bytes, float]:
    """(wav bytes with a correct header, raw pcm16 frames, clip seconds) for
    the first `seconds` of the fixture (24 kHz mono PCM16)."""
    with wave.open(str(FIXTURE), "rb") as src:
        rate = src.getframerate()
        pcm = src.readframes(int(seconds * rate))
        channels, width = src.getnchannels(), src.getsampwidth()
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as dst:
        dst.setnchannels(channels)
        dst.setsampwidth(width)
        dst.setframerate(rate)
        dst.writeframes(pcm)
    return buffer.getvalue(), pcm, len(pcm) / (channels * width * rate)


def _asr_cost(profile: ASRProfile, seconds: float) -> float:
    return seconds / 60 * profile.price_per_minute_usd


def _preview(text: str, limit: int = 60) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def smoke_asr_batch(profile: ASRProfile) -> Outcome:
    wav_bytes, _, seconds = fixture_clip()
    provider = get_asr_batch()
    started = time.perf_counter()
    result = await provider.transcribe_file(
        wav_bytes, filename="smoke.wav", language=SMOKE_LANGUAGE, locale=SMOKE_LOCALE
    )
    latency = time.perf_counter() - started
    ok = bool(result.text.strip())
    detail = (
        f"{len(result.segments)} segment(s), timing={result.timing_source}: "
        f"{_preview(result.text)!r}"
        if ok
        else "provider returned no text"
    )
    return Outcome(
        "asr.batch",
        "PASS" if ok else "FAIL",
        detail,
        profile.key,
        latency,
        _asr_cost(profile, seconds),
    )


async def smoke_asr_realtime(profile: ASRProfile) -> Outcome:
    _, pcm, seconds = fixture_clip()
    finals: list[TranscriptSegment] = []

    async def on_final(segment: TranscriptSegment) -> None:
        finals.append(segment)

    session = get_asr_realtime(
        language=SMOKE_LANGUAGE, locale=SMOKE_LOCALE, on_final_segment=on_final
    )
    chunk = int(REALTIME_CHUNK_SECONDS * 24000) * 2
    started = time.perf_counter()
    async with session:
        for offset in range(0, len(pcm), chunk):
            await session.append_pcm16(pcm[offset : offset + chunk])
            await asyncio.sleep(0.05)
    latency = time.perf_counter() - started
    text = " ".join(s.text for s in finals).strip()
    detail = (
        f"{len(finals)} final segment(s): {_preview(text)!r}"
        if text
        else "no transcript text arrived (see the realtime warnings above)"
    )
    return Outcome(
        "asr.realtime",
        "PASS" if text else "FAIL",
        detail,
        profile.key,
        latency,
        _asr_cost(profile, seconds),
    )


async def smoke_llm(role: LLMRole, profile: LLMProfile) -> Outcome:
    provider = get_llm(role)
    result = await provider.complete_structured(
        prompt=SMOKE_PROMPT, variables={"word": SMOKE_WORD}, schema=SmokeReply
    )
    reply = result.output
    ok = reply.ok and reply.echo.strip() == SMOKE_WORD
    served = result.model
    if result.fallback_used:
        served += f" (refusal fallback; profile model {result.requested_model})"
    detail = (
        f"served by {served}; tokens in {result.usage.total_input_tokens} / out "
        f"{result.usage.output_tokens}; stop {result.stop_reason}; attempts {result.attempts}"
    )
    if not ok:
        detail += f"; unexpected reply ok={reply.ok} echo={_preview(reply.echo)!r}"
    return Outcome(
        role,
        "PASS" if ok else "FAIL",
        detail,
        profile.key,
        result.latency_seconds,
        result.cost_usd,
    )


def _credit_refusal(exc: BaseException) -> tuple[int, str] | None:
    """(status, message) of a no-credit / billing / rate-limit refusal
    somewhere in the cause chain, from either the OpenAI SDK or the LLM
    layer."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, LLMRateLimitError):
            return current.upstream_status or 429, current.message
        if isinstance(current, LLMProviderError) and current.upstream_status in NO_CREDIT_STATUSES:
            return current.upstream_status, current.message
        if isinstance(current, APIStatusError) and current.status_code == 429:
            return 429, current.message
        current = current.__cause__ or current.__context__
    return None


async def smoke_role(role: str) -> Outcome:
    profile: LLMProfile | ASRProfile
    try:
        if ROLE_REQUIREMENTS[role].kind == "llm":
            profile = resolve_llm(cast("LLMRole", role))
        else:
            profile = resolve_asr(cast("ASRRole", role))
    except ModelCatalogError as exc:
        return Outcome(role, "FAIL", f"model catalog: {exc.message}")

    try:
        if isinstance(profile, LLMProfile):
            return await smoke_llm(cast("LLMRole", role), profile)
        if role == "asr.batch":
            return await smoke_asr_batch(profile)
        return await smoke_asr_realtime(profile)
    except Exception as exc:  # noqa: BLE001 -- report every failure as a line, never a traceback
        refusal = _credit_refusal(exc)
        if refusal is not None:
            status, message = refusal
            return Outcome(
                role,
                "NO-CREDIT",
                f"provider refused with HTTP {status} (no credits, billing or rate limited): "
                f"{message}",
                profile.key,
            )
        return Outcome(role, "FAIL", f"{type(exc).__name__}: {exc}", profile.key)


def _format(outcome: Outcome) -> str:
    latency = f"{outcome.latency_seconds:.2f}s" if outcome.latency_seconds is not None else "-"
    cost = f"~${outcome.cost_usd:.5f}" if outcome.cost_usd is not None else "-"
    return (
        f"{outcome.role:<17} {outcome.status:<9} {outcome.profile_key or '-':<32} "
        f"{latency:>7} {cost:>11}  {outcome.detail}"
    )


def exit_code(outcomes: list[Outcome]) -> int:
    failures = [o for o in outcomes if o.status in ("FAIL", "NO-CREDIT")]
    if not failures:
        return 0
    if all(o.status == "NO-CREDIT" for o in failures):
        return 2
    return 1


async def run(roles: list[str]) -> list[Outcome]:
    return [await smoke_role(role) for role in roles]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="One short live call per pipeline role (costs real money).",
        epilog="Exit codes: 0 pass, 1 failure, 2 only 429/402 no-credit/rate-limit failures.",
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--role", choices=sorted(ROLE_REQUIREMENTS), help="one role to test")
    target.add_argument("--all", action="store_true", help="every role in the catalog")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="  [%(levelname)s] %(name)s: %(message)s")
    roles = sorted(ROLE_REQUIREMENTS) if args.all else [args.role]
    outcomes = asyncio.run(run(roles))

    for outcome in outcomes:
        print(_format(outcome))
    total = sum(o.cost_usd or 0.0 for o in outcomes)
    code = exit_code(outcomes)
    summary = {
        0: "all run roles passed",
        1: "FAILED",
        2: "FAILED: provider has no credits or is rate limiting (429/402)",
    }
    print(f"\n{summary[code]} -- estimated spend ~${total:.5f}")
    return code


if __name__ == "__main__":
    sys.exit(main())
