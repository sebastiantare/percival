"""CIE-10 (ICD-10) coding seam -- specs/clinical-extraction: Clinical coding;
tasks.md 3.7; execution plan D7. NOT IMPLEMENTED YET.

This is where advisory CIE-10 candidate codes will attach to the extracted
assessment: attach_code_candidates() receives the assembled extraction and
returns it with Diagnosis.code_candidates filled (code, display, confidence)
from a reference catalog (a non-tenant `cie10_codes` table, normalized text
search over each diagnosis description). Until that catalog exists it
returns the extraction unchanged, so code_candidates is always empty. The
stage already calls it, so implementing 3.7 means filling in this function
and its catalog -- no change to the stage, the schema or the API.
"""

from percival.extraction.schema import ClinicalExtraction


def attach_code_candidates(extraction: ClinicalExtraction) -> ClinicalExtraction:
    """Task 3.7 seam: currently the identity function (no catalog yet)."""
    return extraction
