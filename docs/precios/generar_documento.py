"""Genera el documento de precios y proyecciones de Percival (HTML y, con --pdf, PDF).

Todo sale de los supuestos de la primera sección: cambia un número, vuelve a correr el
script y las tablas, los gráficos y el texto quedan consistentes entre sí.

Uso:
    python docs/precios/generar_documento.py          # solo el HTML
    python docs/precios/generar_documento.py --pdf    # HTML y PDF (necesita Chrome)

Requiere matplotlib, que no es dependencia del proyecto.
"""

from __future__ import annotations

import base64
import io
import subprocess
import sys
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.lines import Line2D
from matplotlib.ticker import FixedLocator, FuncFormatter

AQUI = Path(__file__).resolve().parent
SALIDA_HTML = AQUI / "percival-precios-y-proyecciones.html"
SALIDA_PDF = AQUI / "percival-precios-y-proyecciones.pdf"
FECHA = "29 de noviembre de 2026"

# ============================================================================
# 1. SUPUESTOS
# ============================================================================

# --- Tipo de cambio usado para convertir precios publicados -------------------
CLP_POR_USD = 1000.0  # dólar observado del 19-nov-2026: 1.002
MXN_POR_USD = 17.4  # FIX del 28-jul-2026 (último dato encontrado)

# --- Costo de modelos (precios de lista; medición del 26-nov-2026) ------------
ASR_POR_MINUTO = {
    "hoy": 0.003,  # gpt-4o-mini-transcribe, en vivo; se retira el 2027-02-26
    "lotes": 0.0045,  # gpt-transcribe: audio enviado al terminar o por tramos
    "vivo": 0.017,  # gpt-live-transcribe
}
# Extracción + aviso + nota + informe. Recta que pasa por lo medido (US$0,0256 en una
# consulta de 6,28 min) y por la estimación para 30 min (US$0,065; rango 0,05 a 0,08).
LLM_MEDIDO = (6.28, 0.0256)
LLM_ESTIMADO = (30.0, 0.065)
LLM_POR_MINUTO = (LLM_ESTIMADO[1] - LLM_MEDIDO[1]) / (LLM_ESTIMADO[0] - LLM_MEDIDO[0])
LLM_FIJO = LLM_MEDIDO[1] - LLM_MEDIDO[0] * LLM_POR_MINUTO
ASR_PLAN = "lotes"  # base de planificación: los modelos de hoy se retiran antes de vender

# --- Uso -----------------------------------------------------------------------
MINUTOS_CONSULTA = 20  # igual que el memo
CONSULTAS_POR_HORA = 60 / MINUTOS_CONSULTA
HORAS_PROMEDIO = 50  # horas de consulta grabadas al mes por profesional activo
PROFESIONALES_POR_CLINICA = 8  # el memo habla de 5 a 8 médicos por contrato inicial

# --- Precios -------------------------------------------------------------------
BASE_PROFESIONAL = 29.0  # US$ al mes por profesional activo
HORAS_INCLUIDAS = 20
HORA_ADICIONAL = 0.60  # un centavo de dólar por minuto
PRECIO_CONSULTA_LISTA = 0.75  # memo (año 3) y documento anterior
PRECIO_CONSULTA_VOLUMEN = 0.50
INTEGRADOR_HORA_LISTA = 0.80
INTEGRADOR_HORA_VOLUMEN = 0.60

# --- Contrato por años con una clínica: supuestos propios, sin validar -----------
ANOS_CONTRATO = 3
CLINICA_GRANDE = 50  # profesionales
# profesionales: (instalación, pago único; cuota mensual de la clínica)
COBROS_CLINICA = {PROFESIONALES_POR_CLINICA: (1_000, 150), CLINICA_GRANDE: (3_000, 500)}

# --- Competencia en Chile (publicado al 27-nov-2026, sin IVA) -------------------
NOA_MENSUAL = 39000 / CLP_POR_USD
TELSALUD_BASE = 29900 / CLP_POR_USD
TELSALUD_MINUTOS_INCLUIDOS = 150
TELSALUD_POR_MINUTO = 4900 / CLP_POR_USD / 500

# Tarifa mensual por profesional: (nombre, US$, qué incluye)
TARIFAS = [
    ("Medynota (México)", 399 / MXN_POR_USD, "plan Pro"),
    ("Percival, propuesta", BASE_PROFESIONAL, f"{HORAS_INCLUIDAS} horas incluidas"),
    ("Telsalud (Chile)", TELSALUD_BASE, "2,5 horas incluidas"),
    ("Denia (México)", 549 / MXN_POR_USD, "80 consultas"),
    ("Huli (México)", 590 / MXN_POR_USD, "con expediente clínico"),
    ("AMIA (México)", 600 / MXN_POR_USD, "100 notas"),
    ("Noa Notes (Chile)", NOA_MENSUAL, "ilimitado"),
    ("Freed (EE. UU.)", 39.0, "40 notas"),
    ("Medwyn (México)", 1499 / MXN_POR_USD, "un médico"),
]

# --- Adopción: las curvas del memo (consultas al mes al cierre de cada año) ----
ESCENARIOS = {
    "Conservador": (5_000, 20_000, 50_000),
    "Base": (12_000, 60_000, 180_000),
    "Optimista": (25_000, 150_000, 450_000),
}
MESES_SIN_VENTAS = 4  # el memo lanza en el mes 5

# --- Gasto operacional mensual por año -----------------------------------------
GASTO_MEMO = (6_000, 15_000, 35_000)  # 72 / 180 / 420 mil al año en el memo
GASTO_AUSTERO = (6_000, 15_000, 15_000)  # año 3 congelado en el nivel del año 2

# --- Financiamiento (del memo) --------------------------------------------------
INVERSION = 250_000
PARTICIPACION = 0.125  # ilustrativa: US$250 mil a US$2 millones post-money
MULTIPLOS = (5, 8)  # valor de la empresa como múltiplo del ingreso anualizado
BAJAS_MENSUALES = 0.02  # objetivo del memo; no hay datos
PRESUPUESTO_VENTAS_MEMO = 87_500
CONTRATOS_MEMO = 10
MEDICOS_CHILE = 61_644  # Superintendencia de Salud, citado en el memo
MEMO_BASE = {  # cifras publicadas en el memo, caso base, US$ miles
    "ingresos": (32, 307, 1035),
    "ebitda": (-54, -7, 201),
    "arr3": 1_620_000,
    "multiplo": "4 a 6,5",
}

# ============================================================================
# 2. MODELO
# ============================================================================


def costo_consulta(minutos: float = MINUTOS_CONSULTA, asr: str = ASR_PLAN) -> float:
    return LLM_FIJO + minutos * (LLM_POR_MINUTO + ASR_POR_MINUTO[asr])


COSTO_CONSULTA = costo_consulta()
COSTO_HORA = CONSULTAS_POR_HORA * COSTO_CONSULTA
CONSULTAS_PROMEDIO = HORAS_PROMEDIO * CONSULTAS_POR_HORA


def cobro_propuesta(horas, base=BASE_PROFESIONAL, incluidas=HORAS_INCLUIDAS):
    return base + HORA_ADICIONAL * np.maximum(0, np.asarray(horas, dtype=float) - incluidas)


def cobro_por_consulta(horas, precio=PRECIO_CONSULTA_LISTA):
    return np.asarray(horas, dtype=float) * CONSULTAS_POR_HORA * precio


def cobro_telsalud(horas):
    minutos = 60 * np.asarray(horas, dtype=float)
    extra = np.maximum(0, minutos - TELSALUD_MINUTOS_INCLUIDOS)
    return TELSALUD_BASE + TELSALUD_POR_MINUTO * extra


INGRESO_PROFESIONAL = float(cobro_propuesta(HORAS_PROMEDIO))
COSTO_PROFESIONAL = HORAS_PROMEDIO * COSTO_HORA
MARGEN_PROFESIONAL = INGRESO_PROFESIONAL - COSTO_PROFESIONAL
INGRESO_CLINICA = PROFESIONALES_POR_CLINICA * INGRESO_PROFESIONAL
MARGEN_CLINICA = PROFESIONALES_POR_CLINICA * MARGEN_PROFESIONAL
MARGEN_PROF_CONSULTA = CONSULTAS_PROMEDIO * (PRECIO_CONSULTA_LISTA - COSTO_CONSULTA)
MARGEN_CLINICA_CONSULTA = PROFESIONALES_POR_CLINICA * MARGEN_PROF_CONSULTA
INGRESO_POR_CONSULTA = INGRESO_PROFESIONAL / CONSULTAS_PROMEDIO
COSTO_VENTA_CONTRATO = PRESUPUESTO_VENTAS_MEMO / CONTRATOS_MEMO


def contrato_clinica(profesionales: int) -> dict[str, float]:
    """Una clínica con contrato por años: instalación y cuota mensual además del uso."""
    instalacion, cuota = COBROS_CLINICA[profesionales]
    solo_uso = profesionales * MARGEN_PROFESIONAL
    con_cuota = solo_uso + cuota
    return {
        "instalacion": instalacion,
        "cuota": cuota,
        "solo_uso": solo_uso,
        "con_cuota": con_cuota,
        "total": 12 * ANOS_CONTRATO * con_cuota + instalacion,
        "meses_solo_uso": COSTO_VENTA_CONTRATO / solo_uso,
        "meses": max(0.0, COSTO_VENTA_CONTRATO - instalacion) / con_cuota,
    }


def consultas_por_mes(metas: tuple[int, int, int]) -> list[float]:
    """36 meses: sin ventas al inicio y crecimiento geométrico hasta cada meta anual."""
    uno, dos, tres = metas
    meses = [0.0] * MESES_SIN_VENTAS
    restantes = 12 - MESES_SIN_VENTAS
    inicio = uno / 12
    razon = (uno / inicio) ** (1 / (restantes - 1))
    meses += [inicio * razon**k for k in range(restantes)]
    for desde, hasta in ((uno, dos), (dos, tres)):
        razon = (hasta / desde) ** (1 / 12)
        meses += [desde * razon**k for k in range(1, 13)]
    return meses


@dataclass
class Proyeccion:
    consultas: list[float]
    ingresos: list[float]
    costo: list[float]
    gasto: list[float]

    @property
    def profesionales(self) -> list[float]:
        return [c / CONSULTAS_PROMEDIO for c in self.consultas]

    @property
    def margen(self) -> list[float]:
        return [i - c for i, c in zip(self.ingresos, self.costo, strict=True)]

    @property
    def resultado(self) -> list[float]:
        return [m - g for m, g in zip(self.margen, self.gasto, strict=True)]

    @property
    def caja(self) -> list[float]:
        return list(INVERSION + np.cumsum(self.resultado))

    def anual(self, serie: list[float], ano: int) -> float:
        return float(sum(serie[12 * (ano - 1) : 12 * ano]))

    def mes_sin_caja(self) -> int | None:
        return next((m + 1 for m, saldo in enumerate(self.caja) if saldo < 0), None)

    def mes_equilibrio(self) -> int | None:
        """Primer mes desde el cual el resultado operacional ya no vuelve a ser negativo."""
        resultado = self.resultado
        for mes in range(len(resultado)):
            if all(valor >= 0 for valor in resultado[mes:]):
                return mes + 1
        return None

    def mes_ingreso_anualizado(self, objetivo: float) -> int | None:
        return next((m + 1 for m, i in enumerate(self.ingresos) if 12 * i >= objetivo), None)


def proyectar(metas, gasto=GASTO_MEMO, precio=None, costo=COSTO_CONSULTA) -> Proyeccion:
    """precio: US$ por consulta, fijo o uno por año; por defecto, el de la propuesta."""
    consultas = consultas_por_mes(metas)
    if precio is None:
        precio = INGRESO_POR_CONSULTA
    precios = precio if isinstance(precio, tuple) else (precio,) * 3
    return Proyeccion(
        consultas=consultas,
        ingresos=[c * precios[m // 12] for m, c in enumerate(consultas)],
        costo=[c * costo for c in consultas],
        gasto=[float(gasto[m // 12]) for m in range(36)],
    )


def clinicas_equilibrio(gasto_mensual: float, margen_clinica: float = MARGEN_CLINICA) -> float:
    return gasto_mensual / margen_clinica


# ============================================================================
# 3. FORMATO
# ============================================================================


def num(valor: float, decimales: int = 0) -> str:
    """Formato chileno (1.234,5). Los empates se redondean hacia arriba: 0,155 es 0,16."""
    paso = Decimal(1).scaleb(-decimales)
    redondeado = Decimal(repr(round(float(valor), 9))).quantize(paso, rounding=ROUND_HALF_UP)
    texto = f"{abs(redondeado):,.{decimales}f}"
    texto = texto.replace(",", "_").replace(".", ",").replace("_", ".")
    return ("−" if redondeado < 0 else "") + texto


def usd(valor: float, decimales: int = 0) -> str:
    texto = num(valor, decimales)
    return "−US$" + texto[1:] if texto.startswith("−") else "US$" + texto


def miles(valor: float, decimales: int = 0) -> str:
    return num(valor / 1000, decimales)


def pct(valor: float, decimales: int = 0) -> str:
    return num(100 * valor, decimales) + " %"


def mes(valor: int | None, si_nunca: str = "no ocurre en 36 meses") -> str:
    return si_nunca if valor is None else f"mes {valor}"


def tabla(encabezados: list[str], filas: list[list[str]], texto: int = 1, columnas: str = "",
          clase: str = "") -> str:
    """Las primeras `texto` columnas van a la izquierda y el resto son cifras, salvo que
    `columnas` lo diga una por una ("t" texto, "n" cifra)."""
    columnas = columnas or "t" * texto + "n" * (len(encabezados) - texto)

    def celda(etiqueta: str, valor: str, indice: int) -> str:
        atributo = "" if columnas[indice] == "t" else ' class="num"'
        return f"<{etiqueta}{atributo}>{valor}</{etiqueta}>"

    cabeza = "".join(celda("th", e, i) for i, e in enumerate(encabezados))
    cuerpo = "".join(
        "<tr>" + "".join(celda("td", v, i) for i, v in enumerate(fila)) + "</tr>" for fila in filas
    )
    return f'<table class="{clase}"><tr>{cabeza}</tr>{cuerpo}</table>'


# ============================================================================
# 4. GRÁFICOS
# ============================================================================

SUPERFICIE, TINTA, TINTA_2 = "#ffffff", "#191919", "#666666"
REJILLA, EJE, GRIS = "#e7e7e7", "#c2c2c2", "#9c9c9c"
AZUL, AZUL_CLARO, AZUL_OSCURO = "#257de0", "#84b9f3", "#0f4a96"
NARANJA, AGUA = "#f47230", "#00b894"
ANCHO = 7.3  # pulgadas: ancho útil de una hoja A4 con los márgenes del documento

plt.rcParams["font.family"] = ["Segoe UI", "DejaVu Sans"]
plt.rcParams["svg.fonttype"] = "path"


def usd_g(valor: float, decimales: int = 0) -> str:
    """Como usd(), con el signo peso escapado para que matplotlib no lo lea como fórmula."""
    return usd(valor, decimales).replace("$", r"\$")


def lienzo(alto: float, caja: tuple[float, float, float, float]):
    figura = plt.figure(figsize=(ANCHO, alto), facecolor=SUPERFICIE)
    ejes = figura.add_axes(caja, facecolor=SUPERFICIE)
    ejes.grid(axis="y", color=REJILLA, linewidth=0.8)
    ejes.set_axisbelow(True)
    for lado in ("top", "right", "left"):
        ejes.spines[lado].set_visible(False)
    ejes.spines["bottom"].set_color(EJE)
    ejes.tick_params(axis="both", colors=TINTA_2, labelsize=8, length=0, pad=5)
    return figura, ejes


def punto(ejes, x, y, color, tamano=6.5):
    ejes.plot([x], [y], marker="o", color=color, markersize=tamano, linestyle="none",
              markeredgecolor=SUPERFICIE, markeredgewidth=1.4, clip_on=False, zorder=6)


def rotulo(ejes, x, y, texto, dx=8, dy=0, ha="left", va="center", tamano=8, color=TINTA):
    ejes.annotate(texto, xy=(x, y), xytext=(dx, dy), textcoords="offset points", ha=ha, va=va,
                  color=color, fontsize=tamano, annotation_clip=False, linespacing=1.25)


def leyenda(figura, entradas, x, columnas):
    cuadro = figura.legend(handles=entradas, loc="upper left", bbox_to_anchor=(x, 1.0),
                           ncol=columnas, frameon=False, fontsize=8, handlelength=1.6,
                           columnspacing=1.6, handletextpad=0.6, labelspacing=0.4)
    for texto in cuadro.get_texts():
        texto.set_color(TINTA)


def linea(color, etiqueta, grosor=2.0):
    return Line2D([], [], color=color, linewidth=grosor, label=etiqueta)


def a_imagen(figura, alt: str) -> str:
    memoria = io.BytesIO()
    figura.savefig(memoria, format="svg", facecolor=SUPERFICIE)
    plt.close(figura)
    datos = base64.b64encode(memoria.getvalue()).decode("ascii")
    return f'<img class="grafico" alt="{alt}" src="data:image/svg+xml;base64,{datos}">'


def grafico_tarifas() -> str:
    datos = sorted(TARIFAS, key=lambda fila: fila[1])
    caja = (0.21, 0.13, 0.60, 0.85)
    figura, ejes = lienzo(3.0, caja)
    tope = 100
    ejes.grid(False)
    ejes.grid(axis="x", color=REJILLA, linewidth=0.8)
    ejes.spines["bottom"].set_visible(False)
    ejes.spines["left"].set_visible(True)
    ejes.spines["left"].set_color(EJE)
    ejes.set_xlim(0, tope)
    ejes.set_ylim(len(datos) - 0.5, -0.5)
    grosor = 8.5  # puntos; el extremo redondeado no debe exagerar el valor
    radio = (grosor / 2 / 72) * tope / (ANCHO * caja[2])
    for fila, (nombre, valor, incluye) in enumerate(datos):
        propio = nombre.startswith("Percival")
        ejes.plot([0, valor - radio], [fila, fila], color=AZUL if propio else GRIS,
                  linewidth=grosor, solid_capstyle="round")
        rotulo(ejes, valor, fila, f"{usd_g(valor)} · {incluye}", dx=6)
    ejes.set_yticks(range(len(datos)))
    ejes.set_yticklabels([fila[0] for fila in datos])
    for texto, fila in zip(ejes.get_yticklabels(), datos, strict=True):
        texto.set_color(TINTA)
        if fila[0].startswith("Percival"):
            texto.set_fontweight("semibold")
    ejes.xaxis.set_major_locator(FixedLocator([0, 20, 40, 60, 80, 100]))
    ejes.xaxis.set_major_formatter(FuncFormatter(lambda v, _: "0" if v == 0 else usd_g(v)))
    return a_imagen(figura, "Tarifa mensual por profesional de cada alternativa")


def grafico_cuenta_mensual() -> str:
    figura, ejes = lienzo(3.9, (0.085, 0.125, 0.70, 0.665))
    tope_x, tope_y = 110, 130
    horas = np.linspace(0, tope_x, 441)
    costo = COSTO_HORA * horas
    ejes.fill_between(horas, 0, costo, color=TINTA, alpha=0.08, linewidth=0)
    ejes.plot(horas, costo, color=GRIS, linewidth=1.6)
    por_consulta = cobro_por_consulta(horas)
    visible = por_consulta <= tope_y
    ejes.plot(horas[visible], por_consulta[visible], color=AZUL_CLARO, linewidth=2)
    ejes.plot(horas, np.full_like(horas, NOA_MENSUAL), color=NARANJA, linewidth=2)
    ejes.plot(horas, cobro_telsalud(horas), color=AGUA, linewidth=2)
    ejes.plot(horas, cobro_propuesta(horas), color=AZUL, linewidth=2.6)
    ejes.set_xlim(0, tope_x)
    ejes.set_ylim(0, tope_y)

    for valor, color, texto, va in (
        (float(cobro_telsalud(tope_x)), AGUA, "Telsalud", "center"),
        (float(cobro_propuesta(tope_x)), AZUL, "Propuesta", "center"),
        (COSTO_HORA * tope_x, GRIS, "Nuestro costo", "bottom"),
        (NOA_MENSUAL, NARANJA, "Noa Notes", "top"),
    ):
        punto(ejes, tope_x, valor, color)
        rotulo(ejes, tope_x, valor, f"{texto}, {usd_g(valor)}", va=va)
    salida = tope_y / (CONSULTAS_POR_HORA * PRECIO_CONSULTA_LISTA)
    rotulo(ejes, salida, tope_y,
           f"Por consulta, {usd_g(PRECIO_CONSULTA_LISTA, 2)}:\n"
           f"{usd_g(float(cobro_por_consulta(100)))} con 100 horas",
           dx=-40, dy=-5, ha="right", va="top")

    ejes.xaxis.set_major_locator(FixedLocator(range(0, tope_x + 1, 20)))
    ejes.yaxis.set_major_locator(FixedLocator(range(0, tope_y + 1, 25)))
    ejes.yaxis.set_major_formatter(FuncFormatter(lambda v, _: "0" if v == 0 else usd_g(v)))
    ejes.tick_params(axis="x", length=3, color=EJE)
    ejes.set_xlabel(
        "Horas de consulta grabadas al mes por profesional "
        f"(100 horas = {num(100 * CONSULTAS_POR_HORA)} consultas de {MINUTOS_CONSULTA} minutos)",
        color=TINTA_2, fontsize=8, labelpad=7)
    leyenda(figura, [
        linea(AZUL, f"Percival, propuesta: {usd_g(BASE_PROFESIONAL)} con {HORAS_INCLUIDAS} "
                    f"horas + {usd_g(HORA_ADICIONAL, 2)} por hora", 2.6),
        linea(AZUL_CLARO, f"Percival, por consulta: {usd_g(PRECIO_CONSULTA_LISTA, 2)}"),
        linea(NARANJA, "Noa Notes: tarifa plana, ilimitado"),
        linea(AGUA, "Telsalud: plan Individual + packs de minutos"),
        linea(GRIS, "Nuestro costo en modelos", 1.6),
    ], 0.075, 2)
    return a_imagen(figura, "Cuenta mensual de un profesional según las horas que graba")


def grafico_equilibrio() -> str:
    figura, ejes = lienzo(3.6, (0.085, 0.14, 0.70, 0.70))
    tope_x, tope_y = 190, 40
    clinicas = np.linspace(0, tope_x, 381)
    for ano, gasto in enumerate(GASTO_MEMO, start=1):
        ejes.plot([0, tope_x], [gasto / 1000] * 2, color=GRIS, linewidth=1.2)
        rotulo(ejes, tope_x, gasto / 1000, f"Gasto del año {ano}:\n{usd_g(gasto)} al mes")
    consulta = MARGEN_CLINICA_CONSULTA * clinicas / 1000
    visible = consulta <= tope_y
    ejes.plot(clinicas[visible], consulta[visible], color=AZUL_CLARO, linewidth=2)
    ejes.plot(clinicas, MARGEN_CLINICA * clinicas / 1000, color=AZUL, linewidth=2.6)
    for gasto in GASTO_MEMO:
        necesarias = clinicas_equilibrio(gasto)
        punto(ejes, necesarias, gasto / 1000, AZUL)
        rotulo(ejes, necesarias, gasto / 1000, f"{num(np.ceil(necesarias))} clínicas",
               dx=7, dy=-9, va="top")
        otras = clinicas_equilibrio(gasto, MARGEN_CLINICA_CONSULTA)
        punto(ejes, otras, gasto / 1000, AZUL_CLARO)
        rotulo(ejes, otras, gasto / 1000, num(np.ceil(otras)), dx=-6, dy=8, ha="right",
               va="bottom")
    ejes.set_xlim(0, tope_x)
    ejes.set_ylim(0, tope_y)
    ejes.xaxis.set_major_locator(FixedLocator(range(0, tope_x + 1, 25)))
    ejes.yaxis.set_major_locator(FixedLocator(range(0, tope_y + 1, 10)))
    ejes.yaxis.set_major_formatter(
        FuncFormatter(lambda v, _: "0" if v == 0 else usd_g(v) + " mil"))
    ejes.tick_params(axis="x", length=3, color=EJE)
    ejes.set_xlabel(
        f"Clínicas activas (de {PROFESIONALES_POR_CLINICA} profesionales, "
        f"{HORAS_PROMEDIO} horas al mes cada uno)", color=TINTA_2, fontsize=8, labelpad=7)
    leyenda(figura, [
        linea(AZUL, "Margen bruto mensual con la propuesta", 2.6),
        linea(AZUL_CLARO, f"Margen bruto mensual a {usd_g(PRECIO_CONSULTA_LISTA, 2)} por consulta"),
        linea(GRIS, "Gasto operacional mensual (plan de negocios)", 1.2),
    ], 0.075, 2)
    return a_imagen(figura, "Clínicas necesarias para cubrir el gasto mensual")


TONOS_ESCENARIO = {"Conservador": AZUL_CLARO, "Base": AZUL, "Optimista": AZUL_OSCURO}


def ejes_de_meses(ejes):
    ejes.set_xlim(1, 36)
    ejes.xaxis.set_major_locator(FixedLocator([1, 6, 12, 18, 24, 30, 36]))
    ejes.tick_params(axis="x", length=3, color=EJE)
    ejes.set_xlabel("Mes desde el inicio del plan", color=TINTA_2, fontsize=8, labelpad=7)


def grafico_ingresos(proyecciones: dict[str, Proyeccion]) -> str:
    figura, ejes = lienzo(3.2, (0.10, 0.16, 0.685, 0.74))
    meses = np.arange(1, 37)
    for nombre, proyeccion in proyecciones.items():
        ingresos = np.array(proyeccion.ingresos) / 1000
        ejes.plot(meses, ingresos, color=TONOS_ESCENARIO[nombre], linewidth=2.2)
        punto(ejes, 36, ingresos[-1], TONOS_ESCENARIO[nombre])
        rotulo(ejes, 36, ingresos[-1], f"{nombre}\n{usd_g(ingresos[-1])} mil al mes")
    ejes.set_ylim(0, 150)
    ejes.yaxis.set_major_locator(FixedLocator(range(0, 151, 50)))
    ejes.yaxis.set_major_formatter(
        FuncFormatter(lambda v, _: "0" if v == 0 else usd_g(v) + " mil"))
    ejes_de_meses(ejes)
    leyenda(figura, [linea(TONOS_ESCENARIO[n], n, 2.2) for n in proyecciones], 0.09, 3)
    return a_imagen(figura, "Ingreso mensual proyectado por escenario")


def grafico_caja(proyecciones: dict[str, Proyeccion]) -> str:
    # Margen izquierdo ancho: las etiquetas negativas del eje llevan un signo más.
    figura, ejes = lienzo(3.3, (0.12, 0.16, 0.665, 0.74))
    meses = np.arange(1, 37)
    ejes.plot([1, 36], [0, 0], color=TINTA_2, linewidth=1)
    for nombre, proyeccion in proyecciones.items():
        caja = np.array(proyeccion.caja) / 1000
        color = TONOS_ESCENARIO[nombre]
        ejes.plot(meses, caja, color=color, linewidth=2.2)
        punto(ejes, 36, caja[-1], color)
        rotulo(ejes, 36, caja[-1], f"{nombre}: {usd_g(caja[-1])} mil")
        agotada = proyeccion.mes_sin_caja()
        if agotada:
            # El punto va donde la línea cruza el cero, entre el mes anterior y este.
            antes, despues = caja[agotada - 2], caja[agotada - 1]
            cruce = agotada - 1 + antes / (antes - despues)
            punto(ejes, cruce, 0, color)
            # Una etiqueta abajo a la izquierda y la otra arriba a la derecha: no se pisan.
            if nombre == "Conservador":
                rotulo(ejes, cruce, 0, f"mes {agotada}", dx=-6, dy=-7, ha="right", va="top")
            else:
                rotulo(ejes, cruce, 0, f"mes {agotada}", dx=6, dy=7, ha="left", va="bottom")
    ejes.set_ylim(-350, 400)
    ejes.yaxis.set_major_locator(FixedLocator(range(-300, 401, 100)))
    ejes.yaxis.set_major_formatter(
        FuncFormatter(lambda v, _: "0" if v == 0 else usd_g(v) + " mil"))
    ejes_de_meses(ejes)
    leyenda(figura, [linea(TONOS_ESCENARIO[n], n, 2.2) for n in proyecciones], 0.11, 3)
    return a_imagen(figura, "Caja disponible por escenario con los gastos del plan de negocios")


# ============================================================================
# 5. DOCUMENTO
# ============================================================================

ESTILO = """
  @page { size: A4; margin: 13mm 12mm; }
  * { box-sizing: border-box; }
  body { font-family: "Segoe UI", -apple-system, Helvetica, Arial, sans-serif; color: #1a2332;
         font-size: 10pt; line-height: 1.5; margin: 0; }
  .portada { padding: 26px 0 16px; border-bottom: 4px solid #0e3a5f; margin-bottom: 16px; }
  .portada h1 { font-size: 25pt; margin: 0 0 2px; color: #0e3a5f; letter-spacing: -0.4px; }
  .portada .sub { font-size: 12pt; color: #40546b; margin-bottom: 10px; }
  .portada .meta { font-size: 9pt; color: #5d6f83; }
  h2 { font-size: 13.5pt; color: #0e3a5f; border-bottom: 2px solid #d7e1ea; padding-bottom: 3px;
       margin: 22px 0 8px; break-after: avoid; }
  h3 { font-size: 10.5pt; color: #16436b; margin: 14px 0 4px; break-after: avoid; }
  p { margin: 6px 0; }
  ul, ol { margin: 6px 0; padding-left: 20px; }
  li { margin-bottom: 4px; }
  table { width: 100%; border-collapse: collapse; margin: 8px 0 12px; font-size: 9pt;
          break-inside: avoid; }
  th { background: #0e3a5f; color: #fff; text-align: left; padding: 5px 8px; font-weight: 600;
       vertical-align: bottom; }
  td { border-bottom: 1px solid #dde5ec; padding: 4px 8px; vertical-align: top; }
  tr:nth-child(even) td { background: #f4f7fa; }
  .num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
  tr.fuerte td { font-weight: 600; color: #0e3a5f; }
  .caja { background: #eef4f9; border-left: 4px solid #0e3a5f; padding: 9px 13px; margin: 10px 0;
          break-inside: avoid; }
  .caja p:first-child { margin-top: 0; } .caja p:last-child { margin-bottom: 0; }
  .alerta { background: #fdf3ec; border-left-color: #c2571a; }
  figure { margin: 12px 0 14px; break-inside: avoid; }
  figure h3 { margin-top: 0; }
  figure .bajada { font-size: 9pt; color: #5d6f83; margin: 0 0 4px; }
  .grafico { width: 100%; display: block; }
  .nota { font-size: 8pt; color: #6b7c8f; margin: 4px 0; }
  .fuentes { font-size: 8pt; color: #4f6074; columns: 2; column-gap: 28px; }
  .fuentes li { margin-bottom: 2px; break-inside: avoid; }
  .junto { break-inside: avoid; }
  a { color: #16436b; }
  strong { color: #0e3a5f; }
  .salto { break-before: page; }
"""


def figura_html(titulo: str, bajada: str, imagen: str, nota: str = "") -> str:
    pie = f'<p class="nota">{nota}</p>' if nota else ""
    return f'<figure><h3>{titulo}</h3><p class="bajada">{bajada}</p>{imagen}{pie}</figure>'


def construir() -> str:
    proyecciones = {nombre: proyectar(metas) for nombre, metas in ESCENARIOS.items()}
    base = proyecciones["Base"]
    base_austero = proyectar(ESCENARIOS["Base"], gasto=GASTO_AUSTERO)
    base_consulta = proyectar(ESCENARIOS["Base"], precio=(0.90, 0.80, 0.75))

    horas_paridad = HORAS_INCLUIDAS + (NOA_MENSUAL - BASE_PROFESIONAL) / HORA_ADICIONAL
    costo_hora_vivo = CONSULTAS_POR_HORA * costo_consulta(asr="vivo")
    cac_memo = PRESUPUESTO_VENTAS_MEMO / CONTRATOS_MEMO
    ltv_clinica = MARGEN_CLINICA / BAJAS_MENSUALES
    profesionales_para_cac = cac_memo / 9 / MARGEN_PROFESIONAL
    ingreso_anual_prof = 12 * INGRESO_PROFESIONAL
    recupera = {m: INVERSION / PARTICIPACION / m for m in MULTIPLOS}
    contrato_tipo = contrato_clinica(PROFESIONALES_POR_CLINICA)
    contrato_grande = contrato_clinica(CLINICA_GRANDE)

    partes: list[str] = []
    agregar = partes.append

    # ----------------------------------------------------------------- portada
    agregar(f"""
<div class="portada">
  <h1>Percival: precios y proyecciones</h1>
  <div class="sub">Cómo cobrar, cuánto ganaríamos y qué significa para levantar capital</div>
  <div class="meta"><strong>Documento de trabajo para discutir entre socios</strong> ·
  Lonco Biotech SpA · {FECHA} · Confidencial</div>
</div>
<div class="caja">
  <p><strong>Para qué es.</strong> Propone una forma de cobrar, muestra cuánto ganaríamos
  según la cantidad de clientes y recalcula las proyecciones del plan de negocios con dos
  datos nuevos: el costo medido en la primera prueba real y los precios que ya se cobran en
  Chile. Nada está decidido; al final hay cinco preguntas para resolver entre los dos.</p>
  <p><strong>Qué es «el plan de negocios».</strong> Es el documento que se escribió en julio
  de 2026 para pedir {usd(INVERSION)} a inversionistas
  (<code>docs/investor/percival-investment-memo.pdf</code>, en inglés). Dice cuánto
  cobraríamos, cuántos clientes tendríamos y cuánto gastaríamos; contra eso comparo.</p>
  <p><strong>Cómo leer las cifras.</strong> Todo en dólares y sin IVA. <em>Medido</em> es lo
  que salió de la prueba del 26 de noviembre. <em>Publicado</em> es un precio visible en el
  sitio del proveedor al 27 de noviembre. <em>Supuesto</em> es una estimación nuestra. Todavía
  no hay clientes pagando, así que todo lo que depende de ventas es supuesto. Las proyecciones
  son escenarios para discutir, no compromisos, y los precios de terceros pueden haber
  cambiado.</p>
</div>
""")

    # ----------------------------------------------------------------- resumen
    veces_noa = float(cobro_por_consulta(HORAS_PROMEDIO)) / NOA_MENSUAL
    agregar(f"""
<h2>1. Resumen</h2>
<ul>
  <li><strong>Costo.</strong> Procesar una consulta de {MINUTOS_CONSULTA} minutos cuesta
  {usd(COSTO_CONSULTA, 2)} en modelos ({usd(costo_consulta(30), 2)} si dura 30). El plan de
  negocios suponía entre US$0,30 y US$0,40.</li>
  <li><strong>Mercado.</strong> En Chile este servicio ya se vende entre US$30 y US$39 al mes
  por profesional. A {usd(PRECIO_CONSULTA_LISTA, 2)} por consulta, un profesional con
  {num(CONSULTAS_PROMEDIO)} consultas al mes nos pagaría
  {usd(float(cobro_por_consulta(HORAS_PROMEDIO)))}: {num(veces_noa, 1)} veces lo que cobra
  Noa Notes.</li>
  <li><strong>Propuesta.</strong> Cobrar {usd(BASE_PROFESIONAL)} al mes por profesional, con
  {HORAS_INCLUIDAS} horas de consulta incluidas, y {usd(HORA_ADICIONAL, 2)} por cada hora
  adicional.</li>
  <li><strong>Por cliente.</strong> Un profesional promedio dejaría
  {usd(INGRESO_PROFESIONAL)} al mes con {pct(MARGEN_PROFESIONAL / INGRESO_PROFESIONAL)} de
  margen bruto. Una clínica de {PROFESIONALES_POR_CLINICA} profesionales,
  {usd(INGRESO_CLINICA)} de ingreso y {usd(MARGEN_CLINICA)} de margen.</li>
  <li><strong>Equilibrio.</strong> Cubrir un gasto de {usd(GASTO_MEMO[1])} al mes requiere
  {num(np.ceil(clinicas_equilibrio(GASTO_MEMO[1])))} clínicas
  ({num(np.ceil(clinicas_equilibrio(GASTO_MEMO[1])) * PROFESIONALES_POR_CLINICA)}
  profesionales).</li>
  <li><strong>Clínicas grandes.</strong> Con contrato por años, instalación y cuota mensual
  de clínica, una de {CLINICA_GRANDE} profesionales dejaría {usd(contrato_grande["con_cuota"])}
  de margen al mes y devolvería el costo de venderle en {num(contrato_grande["meses"])} meses.
  Una de {PROFESIONALES_POR_CLINICA} tardaría {num(contrato_tipo["meses"])}.</li>
  <li><strong>Proyección.</strong> Con la misma adopción del caso base del plan de negocios,
  el ingreso anualizado al cierre del año 3 sería {usd(12 * base.ingresos[-1] / 1000)} mil,
  no US$1,62 millones. Con los gastos de ese plan, los {usd(INVERSION)} se acaban en el
  {mes(base.mes_sin_caja())}.</li>
  <li><strong>Lo que hay que decidir.</strong> Si cobramos al precio de mercado, hay que
  ajustar los gastos o la meta de clientes del plan de negocios antes de mostrarlo.</li>
</ul>
""")

    # ------------------------------------------------------------------ costos
    filas = [
        [
            f"{minutos} minutos",
            usd(costo_consulta(minutos, "hoy"), 2),
            f"<strong>{usd(costo_consulta(minutos, 'lotes'), 2)}</strong>",
            usd(costo_consulta(minutos, "vivo"), 2),
        ]
        for minutos in (15, 20, 30)
    ]
    agregar(f"""
<h2>2. Lo que nos cuesta</h2>
<p>La consulta real medida (6 minutos 17 segundos, por micrófono) costó US$0,0445:
transcripción US$0,0189, extracción de datos clínicos US$0,0227 y el resto (aviso de frases
por confirmar, nota e informe) US$0,0029. De ahí se extrapola a consultas más largas.</p>
{tabla(["Costo por consulta", "Modelo de hoy, en vivo", "Sucesor, audio por tramos",
        "Sucesor, en vivo"], filas)}
<p>Todo el documento usa la columna del medio. Los dos modelos de transcripción de hoy se
retiran el 26 de febrero de 2027, antes de que tengamos ventas. Por hora de consulta grabada
el costo es {usd(COSTO_HORA, 2)}.</p>
<p class="nota">Medido: la consulta de 6 minutos. Supuesto: la extrapolación a 15, 20 y 30
minutos; falta medir una consulta real de esa duración. No incluye reintentos, regenerar una
ficha, informes adicionales ni pre-diagnóstico. Precios de lista de OpenAI.</p>
""")

    # ----------------------------------------------------------------- mercado
    mercado = [
        ["Noa Notes (Doctoralia)", "Chile", "CLP 39.000 al mes por profesional",
         "Notas ilimitadas", usd(NOA_MENSUAL)],
        ["Telsalud, Sofía Copiloto", "Chile", "CLP 29.900 + IVA al mes",
         "150 minutos; pack de 500 minutos por CLP 4.900", usd(TELSALUD_BASE)],
        ["Denia", "México", "MXN 549 al mes", "80 consultas (dato de su demo)",
         usd(549 / MXN_POR_USD)],
        ["Medynota", "México", "MXN 399 al mes", "Plan Pro", usd(399 / MXN_POR_USD)],
        ["Huli", "México", "Desde MXN 590 + IVA al mes", "Notas con IA y expediente",
         usd(590 / MXN_POR_USD)],
        ["Medwyn", "México", "MXN 1.499 al mes por médico", "", usd(1499 / MXN_POR_USD)],
        ["Freed", "EE. UU.", "US$39 al mes", "40 notas; ilimitado entre US$59 y US$119",
         usd(39)],
        ["Abridge, Suki, Nabla, Dragon Copilot", "EE. UU.", "Sin precio público",
         "Estimaciones de terceros", "US$120 a US$900"],
    ]
    apis = [
        ["AWS HealthScribe", "US$0,10 por minuto", "US$6,00", "Solo inglés"],
        ["Amazon Connect Health", "US$99 al mes por usuario, hasta 600 atenciones", "",
         "Solo inglés"],
        ["Corti", "Transcripción US$0,0065 por minuto, más tokens de generación",
         "US$0,39 más generación", "Piezas para construir; no confirma español"],
        ["Nabla", "Por médico, sin precio público", "", "API y marca blanca"],
    ]
    agregar(f"""
<h2>3. Lo que cobra el mercado</h2>
<p>La categoría existe y está poblada. Casi todos cobran una tarifa mensual por profesional;
el cobro por minuto o por consulta aparece solo en las API para desarrolladores.</p>
{tabla(["Producto", "País", "Precio publicado", "Qué incluye", "US$ al mes"], mercado, texto=4)}
{figura_html(
    "Nuestra tarifa base quedaría entre las más bajas",
    "Tarifa mensual por profesional, en dólares, y qué incluye cada una",
    grafico_tarifas(),
    "Publicado al 27 de noviembre de 2026, sin IVA. Conversión: CLP 1.000 y MXN 17,4 por "
    "dólar. Denia: dato de su demostración, no encontrado en línea.")}
<h3>API para desarrolladores, lo más parecido a Percival</h3>
{tabla(["Producto", "Precio publicado", "Por hora de audio", "Observación"], apis, texto=4)}
<p>No encontré una API en español que entregue la nota en el formato propio de cada clínica.
Es la diferencia que tenemos; el precio de referencia, en cambio, lo ponen las aplicaciones
para médicos.</p>
""")

    # ----------------------------------------------------------------- opciones
    niveles = (10, 50, 100)

    def fila_opcion(nombre, funcion, margen=True):
        cobros = [float(funcion(h)) for h in niveles]
        celdas = [nombre] + [usd(c) for c in cobros]
        if margen:
            celdas.append(pct(1 - HORAS_PROMEDIO * COSTO_HORA / cobros[1]))
        else:
            celdas.append("")
        return celdas

    opciones = [
        fila_opcion(f"Por consulta, {usd(PRECIO_CONSULTA_LISTA, 2)} (plan de negocios)",
                    cobro_por_consulta),
        fila_opcion(f"Por consulta, {usd(PRECIO_CONSULTA_VOLUMEN, 2)} (por volumen)",
                    lambda h: cobro_por_consulta(h, PRECIO_CONSULTA_VOLUMEN)),
        fila_opcion(f"<strong>Propuesta: {usd(BASE_PROFESIONAL)} con {HORAS_INCLUIDAS} horas "
                    f"+ {usd(HORA_ADICIONAL, 2)} por hora</strong>", cobro_propuesta),
        fila_opcion("Paridad con Noa: US$39 con 40 horas + US$0,60 por hora",
                    lambda h: cobro_propuesta(h, 39.0, 40)),
        fila_opcion("Referencia: Noa Notes", lambda h: NOA_MENSUAL, margen=False),
        fila_opcion("Referencia: Telsalud", cobro_telsalud, margen=False),
        ["Nuestro costo en modelos"] + [usd(h * COSTO_HORA) for h in niveles] + [""],
    ]
    agregar(f"""
<h2>4. Opciones de precio</h2>
<p>Lo que pagaría un profesional al mes según cuántas horas de consulta graba
({num(niveles[0] * CONSULTAS_POR_HORA)}, {num(niveles[1] * CONSULTAS_POR_HORA)} y
{num(niveles[2] * CONSULTAS_POR_HORA)} consultas de {MINUTOS_CONSULTA} minutos).</p>
{tabla(["Estructura", f"{niveles[0]} horas", f"{niveles[1]} horas", f"{niveles[2]} horas",
        f"Margen bruto a {niveles[1]} horas"], opciones)}
<div class="caja">
  <p><strong>Propuesta para discutir</strong></p>
  <ul>
    <li><strong>Clínicas, venta directa:</strong> {usd(BASE_PROFESIONAL)} al mes por
    profesional activo (unos CLP {num(BASE_PROFESIONAL * CLP_POR_USD)}), con
    {HORAS_INCLUIDAS} horas de consulta incluidas, que se suman en una bolsa común de la
    clínica. Hora adicional a {usd(HORA_ADICIONAL, 2)}: un centavo de dólar por minuto, lo
    mismo que cobra Telsalud en sus packs.</li>
    <li><strong>Incluye:</strong> transcripción, datos clínicos estructurados, nota, el primer
    formato propio de la clínica y acceso por API.</li>
    <li><strong>Integradores</strong> (software de clínicas, telemedicina):
    {usd(INTEGRADOR_HORA_LISTA, 2)} por hora procesada, bajando a
    {usd(INTEGRADOR_HORA_VOLUMEN, 2)} sobre 5.000 horas al mes. Margen bruto de
    {pct(1 - COSTO_HORA / INTEGRADOR_HORA_LISTA)} y
    {pct(1 - COSTO_HORA / INTEGRADOR_HORA_VOLUMEN)}.</li>
    <li><strong>Adicionales:</strong> cada formato extra, con un cobro único por definir;
    pre-diagnóstico, cuando exista.</li>
    <li><strong>Clínicas grandes, contrato por años:</strong> además, una instalación (pago
    único por armar sus formatos y conectar su sistema) y una cuota mensual de clínica por
    mantenerlos. Montos y efecto en la sección 5.</li>
    <li><strong>Piloto:</strong> 30 días o 100 consultas sin costo, para medir el uso real.</li>
  </ul>
</div>
<p><strong>Por qué esta estructura.</strong> Con menos de {num(horas_paridad)} horas al mes
el profesional paga menos que en Noa, y a cualquier volumen paga menos que en Telsalud. El
margen no baja de {pct(1 - 100 * COSTO_HORA / float(cobro_propuesta(100)))} ni siquiera con
100 horas, porque el uso alto se cobra. Y se puede medir con lo que ya existe: cada sesión
lleva la referencia del profesional y sus minutos; falta agregar el conteo mensual de
profesionales activos.</p>
{figura_html(
    "El precio por consulta se aleja del mercado apenas el profesional usa el servicio",
    "Cuenta mensual de un profesional, en dólares, según las horas de consulta que graba",
    grafico_cuenta_mensual(),
    "Telsalud: su plan incluye ficha y agenda. Noa Notes: «ilimitado» según su sitio; no pude "
    "confirmar si tiene un tope de uso razonable.")}
""")

    # -------------------------------------------------------------- por cliente
    por_profesional = []
    for horas in (10, 20, 50, 100):
        cobro, costo = float(cobro_propuesta(horas)), horas * COSTO_HORA
        por_profesional.append([
            f"{horas} horas ({num(horas * CONSULTAS_POR_HORA)} consultas)", usd(cobro),
            usd(costo), usd(cobro - costo), pct(1 - costo / cobro)])
    por_clinica = []
    for profesionales in (4, 8, 20, 50):
        por_clinica.append([
            f"{profesionales} profesionales", usd(profesionales * INGRESO_PROFESIONAL),
            usd(12 * profesionales * INGRESO_PROFESIONAL),
            usd(profesionales * MARGEN_PROFESIONAL),
            usd(12 * profesionales * MARGEN_PROFESIONAL)])
    contratos = []
    for profesionales in COBROS_CLINICA:
        contrato = contrato_clinica(profesionales)
        contratos.append([
            f"{profesionales} profesionales", usd(contrato["instalacion"]),
            usd(contrato["cuota"]), usd(contrato["con_cuota"]), usd(contrato["total"]),
            f"{num(contrato['meses_solo_uso'])} meses", f"{num(contrato['meses'])} meses"])
    agregar(f"""
<h2>5. Cuánto deja cada cliente</h2>
<h3>Un profesional, según cuánto usa el servicio</h3>
{tabla(["Uso al mes", "Paga", "Nos cuesta", "Margen bruto", "Margen"], por_profesional)}
<h3>Una clínica, con profesionales de {HORAS_PROMEDIO} horas al mes</h3>
{tabla(["Tamaño", "Ingreso mensual", "Ingreso anual", "Margen bruto mensual",
        "Margen bruto anual"], por_clinica)}
<p class="nota">Supuesto central: {HORAS_PROMEDIO} horas grabadas al mes por profesional
activo ({num(CONSULTAS_PROMEDIO)} consultas de {MINUTOS_CONSULTA} minutos). El plan de
negocios suponía 300 consultas. No hay datos de uso real; es lo primero que debe medir el
piloto.</p>
<h3>Con contrato por años: instalación y cuota mensual de la clínica</h3>
<p>Las tablas anteriores cobran solo por el uso de cada profesional. En un contrato de
{ANOS_CONTRATO} años se le puede cobrar además a la clínica por lo que la competencia no
vende: una instalación (armar sus formatos y conectar su sistema) y una cuota mensual por
mantenerlos. Los clientes son los mismos, el margen sube, y el costo de venderle
({usd(COSTO_VENTA_CONTRATO)} por contrato en el plan de negocios) se recupera antes.</p>
{tabla(["Tamaño", "Instalación", "Cuota mensual", "Margen mensual",
        f"Margen en {ANOS_CONTRATO} años", "Recupera la venta, solo uso", "Con estos cobros"],
       contratos)}
<p class="nota">Supuesto sin validar: los montos de instalación y cuota son míos y ninguna
clínica los ha visto. La instalación se cuenta completa como margen, porque el trabajo lo
hacemos nosotros. Sin descuento por volumen, que una clínica grande va a pedir; venderle a una
clínica grande además toma más tiempo y puede costar más que {usd(COSTO_VENTA_CONTRATO)}. Las
proyecciones de la sección 7 no incluyen estos cobros.</p>
""")

    # -------------------------------------------------------- con X clientes
    con_clientes = []
    for clinicas in (10, 25, 50, 100, 200):
        margen = clinicas * MARGEN_CLINICA
        con_clientes.append(
            [num(clinicas), num(clinicas * PROFESIONALES_POR_CLINICA),
             usd(clinicas * INGRESO_CLINICA), usd(margen)]
            + [usd(margen - gasto) for gasto in GASTO_MEMO])
    equilibrio = []
    for ano, gasto in enumerate(GASTO_MEMO, start=1):
        propuesta = np.ceil(clinicas_equilibrio(gasto))
        consulta = np.ceil(clinicas_equilibrio(gasto, MARGEN_CLINICA_CONSULTA))
        equilibrio.append([
            f"Año {ano} del plan de negocios: {usd(gasto)} al mes", num(propuesta),
            num(propuesta * PROFESIONALES_POR_CLINICA),
            pct(propuesta * PROFESIONALES_POR_CLINICA / MEDICOS_CHILE, 1), num(consulta)])
    agregar(f"""
<h2>6. Cuánto ganamos con X clientes y cuántos necesitamos</h2>
<p>Una clínica tipo ({PROFESIONALES_POR_CLINICA} profesionales) deja {usd(MARGEN_CLINICA)} de
margen bruto al mes. La tabla muestra el resultado mensual, después de pagar los modelos,
para tres niveles de gasto operacional: los del plan de negocios para los años 1, 2 y 3.</p>
{tabla(["Clínicas", "Profesionales", "Ingreso mensual", "Margen bruto mensual"]
       + [f"Resultado con gasto de {usd(g)}" for g in GASTO_MEMO], con_clientes, texto=0)}
{figura_html(
    f"Con la propuesta se necesitan {num(np.ceil(clinicas_equilibrio(GASTO_MEMO[1])))} "
    f"clínicas para cubrir un gasto de {usd(GASTO_MEMO[1])} al mes",
    "Margen bruto mensual según clínicas activas, frente al gasto operacional de cada año",
    grafico_equilibrio(),
    "Los números sin la palabra «clínicas» son el punto de equilibrio si el mercado pagara "
    f"{usd(PRECIO_CONSULTA_LISTA, 2)} por consulta.")}
{tabla(["Gasto operacional a cubrir", "Clínicas necesarias", "Profesionales",
        "De los médicos de Chile", f"Clínicas a {usd(PRECIO_CONSULTA_LISTA, 2)} por consulta"],
       equilibrio)}
<p>Hoy el único gasto fijo del servicio es de unos US$10 al mes, porque el servidor ya es de
la empresa: operar se paga con el primer profesional que contrate. El punto de equilibrio que
importa es el del plan con sueldos y ventas.</p>
""")

    # ------------------------------------------------------------- proyecciones
    escenarios = []
    for nombre, proyeccion in proyecciones.items():
        fila = [nombre]
        for ano in (1, 2, 3):
            fila.append(num(proyeccion.profesionales[12 * ano - 1]))
        fila += [
            num(proyeccion.profesionales[-1] / PROFESIONALES_POR_CLINICA),
            usd(proyeccion.ingresos[-1]),
            usd(12 * proyeccion.ingresos[-1]),
            mes(proyeccion.mes_sin_caja(), "no se acaba"),
        ]
        escenarios.append(fila)

    def fila_anual(nombre, funcion, formato=miles):
        return [nombre] + [formato(funcion(ano)) for ano in (1, 2, 3)]

    estado = [
        ["Profesionales activos al cierre"]
        + [num(base.profesionales[12 * a - 1]) for a in (1, 2, 3)],
        ["Clínicas al cierre"]
        + [num(base.profesionales[12 * a - 1] / PROFESIONALES_POR_CLINICA) for a in (1, 2, 3)],
        fila_anual("Consultas procesadas (miles)", lambda a: base.anual(base.consultas, a)),
        fila_anual("Ingresos", lambda a: base.anual(base.ingresos, a)),
        fila_anual("Costo de modelos", lambda a: -base.anual(base.costo, a)),
        fila_anual("Margen bruto", lambda a: base.anual(base.margen, a)),
        fila_anual("Gasto operacional (plan de negocios)", lambda a: -base.anual(base.gasto, a)),
        fila_anual("Resultado operacional", lambda a: base.anual(base.resultado, a)),
        ["Caja al cierre, partiendo con " + usd(INVERSION)]
        + [miles(base.caja[12 * a - 1]) for a in (1, 2, 3)],
        ["Resultado operacional en el plan de negocios"] + [num(v) for v in MEMO_BASE["ebitda"]],
    ]
    combinaciones = [
        ["Plan de negocios, tal como está", usd(MEMO_BASE["arr3"]), num(MEMO_BASE["ebitda"][2]),
         "equilibrio en el año 2"],
        [f"Precio del plan de negocios con el costo medido ({usd(COSTO_CONSULTA, 2)})",
         usd(12 * base_consulta.ingresos[-1]),
         miles(base_consulta.anual(base_consulta.resultado, 3)),
         f"equilibrio en el {mes(base_consulta.mes_equilibrio())}; supone que el mercado paga "
         "3 a 6 veces la tarifa de Noa"],
        ["Propuesta con los gastos del plan de negocios", usd(12 * base.ingresos[-1]),
         miles(base.anual(base.resultado, 3)),
         f"la caja se acaba en el {mes(base.mes_sin_caja())}"],
        [f"Propuesta con el gasto del año 3 congelado en {usd(GASTO_AUSTERO[2])} al mes",
         usd(12 * base_austero.ingresos[-1]),
         miles(base_austero.anual(base_austero.resultado, 3)),
         f"equilibrio en el {mes(base_austero.mes_equilibrio())}; caja mínima de "
         f"{usd(min(base_austero.caja))}"],
    ]
    crecimiento = [(ESCENARIOS["Base"][a] / ESCENARIOS["Base"][a - 1]) ** (1 / 12) - 1
                   for a in (1, 2)]
    agregar(f"""
<h2>7. Proyecciones a tres años</h2>
<p>Uso las mismas curvas de adopción del plan de negocios (consultas al mes al cierre de cada
año, con ventas desde el mes 5) y cambio dos cosas: el costo, por el medido, y el precio, por
el de la propuesta. Las consultas se convierten en profesionales a razón de
{num(CONSULTAS_PROMEDIO)} consultas al mes cada uno.</p>
{tabla(["Escenario", "Profesionales, año 1", "Año 2", "Año 3", "Clínicas, año 3",
        "Ingreso mensual, año 3", "Ingreso anualizado", "Los US$250.000 se acaban"],
       escenarios)}
{figura_html(
    "Para igualar el ingreso del caso base del plan de negocios haría falta la adopción del "
    "caso optimista",
    "Ingreso mensual con la propuesta, por escenario de adopción",
    grafico_ingresos(proyecciones),
    "El caso base del plan de negocios llega a US$135 mil al mes en el mes 36, casi lo mismo "
    "que el caso optimista con la propuesta.")}
<h3>Caso base con la propuesta, en miles de dólares</h3>
{tabla(["", "Año 1", "Año 2", "Año 3"], estado)}
<h3>El mismo caso base, con otras combinaciones de precio y gasto</h3>
{tabla(["Combinación", "Ingreso anualizado, año 3", "Resultado del año 3 (US$ miles)",
        "Qué pasa"], combinaciones, columnas="tnnt")}
{figura_html(
    "Con los gastos del plan de negocios, los US$250.000 no alcanzan en dos de los tres "
    "escenarios",
    "Caja disponible, en miles de dólares, con la propuesta y los gastos del plan de negocios",
    grafico_caja(proyecciones),
    "En el plan de negocios el gasto sube a US$35.000 al mes en el año 3 (siete personas). En "
    "la práctica el gasto se ajustaría a las ventas; el gráfico muestra qué pasa si no se "
    "ajusta.")}
""")

    # ------------------------------------------------------------------ metricas
    burn = [-base.anual(base.resultado, a) / 12 for a in (1, 2)]
    metricas = [
        ["Etapa", "Sin ingresos. Primera consulta real procesada el 26 de noviembre de 2026",
         "Hecho"],
        ["Clientes pagando", "0", "Hecho"],
        [f"Costo variable por consulta de {MINUTOS_CONSULTA} minutos", usd(COSTO_CONSULTA, 2),
         "Medido y extrapolado"],
        ["Ingreso mensual por profesional", usd(INGRESO_PROFESIONAL),
         f"Supuesto ({HORAS_PROMEDIO} horas)"],
        ["Margen bruto", pct(MARGEN_PROFESIONAL / INGRESO_PROFESIONAL), "Derivado"],
        ["Ingreso mensual por clínica", usd(INGRESO_CLINICA),
         f"Supuesto ({PROFESIONALES_POR_CLINICA} profesionales)"],
        ["Crecimiento mensual", f"{pct(crecimiento[0])} en el año 2 y {pct(crecimiento[1])} en "
         "el año 3", "Curva del plan, caso base"],
        ["Ingreso anualizado al cierre del año 3",
         " / ".join(usd(12 * p.ingresos[-1] / 1000) + " mil" for p in proyecciones.values()),
         "Conservador / base / optimista"],
        ["Clínicas que se dan de baja al mes", pct(BAJAS_MENSUALES),
         "Objetivo del plan; sin datos"],
        ["Valor de una clínica como cliente", usd(ltv_clinica),
         "Margen dividido por bajas"],
        ["Costo máximo de conseguir una clínica",
         f"{usd(9 * MARGEN_CLINICA)} para recuperarlo en 9 meses; {usd(ltv_clinica / 4)} para "
         "que el valor de vida sea 4 veces el costo", "Objetivos del plan"],
        ["Costo de conseguir un contrato",
         f"{usd(cac_memo)} ({usd(PRESUPUESTO_VENTAS_MEMO)} para {CONTRATOS_MEMO} contratos); "
         f"con una clínica tipo se recupera en {num(cac_memo / MARGEN_CLINICA)} meses",
         "Cálculo sobre el plan"],
        ["Punto de equilibrio",
         f"{num(np.ceil(clinicas_equilibrio(GASTO_MEMO[1])))} clínicas con gasto de "
         f"{usd(GASTO_MEMO[1])} al mes; {num(np.ceil(clinicas_equilibrio(GASTO_MEMO[2])))} con "
         f"{usd(GASTO_MEMO[2])}", "Derivado"],
        ["Pérdida mensual promedio", f"{usd(burn[0])} en el año 1 y {usd(burn[1])} en el año 2",
         "Caso base, gastos del plan"],
        ["Meses de caja con " + usd(INVERSION),
         f"{num(base.mes_sin_caja() - 1)} con los gastos del plan de negocios; no se acaba con "
         "el gasto congelado", "Caso base"],
        ["Monto a levantar", f"{usd(INVERSION)}; {pct(PARTICIPACION, 1)} a US$2 millones de "
         "valorización", "Plan de negocios (ilustrativo)"],
        ["Tamaño del mercado en Chile",
         f"{num(MEDICOS_CHILE)} médicos por {usd(ingreso_anual_prof)} al año: "
         f"{usd(MEDICOS_CHILE * ingreso_anual_prof / 1e6, 1)} millones si todos lo usaran; "
         f"{usd(0.2 * MEDICOS_CHILE * ingreso_anual_prof / 1e6, 1)} millones con el 20 %",
         "Cálculo propio; solo médicos"],
    ]
    agregar(f"""
<h2>8. Métricas para levantar capital</h2>
<p>Lo que un inversionista va a preguntar, con el valor que hoy podemos sostener y de dónde
sale. Casi todo es supuesto; el piloto sirve para reemplazarlo por datos.</p>
{tabla(["Métrica", "Valor", "Origen"], metricas, texto=3)}
<div class="caja alerta">
  <p><strong>El punto débil: el costo de vender.</strong> El plan de negocios destina
  {usd(PRESUPUESTO_VENTAS_MEMO)} a conseguir {CONTRATOS_MEMO} contratos, es decir
  {usd(cac_memo)} por contrato. Al precio de mercado, una clínica de
  {PROFESIONALES_POR_CLINICA} profesionales tarda {num(cac_memo / MARGEN_CLINICA)} meses en
  devolver eso. Para recuperarlo en 9 meses, cada contrato debería traer al menos
  {num(np.ceil(profesionales_para_cac))} profesionales, o el costo de venta debería bajar a
  {usd(9 * MARGEN_CLINICA)}. Eso empuja hacia contratos grandes con instalación y cuota
  (sección 5) o integradores, y lejos de vender clínica por clínica.</p>
</div>
""")

    # -------------------------------------------------------------------- retorno
    retorno = []
    for nombre, proyeccion in proyecciones.items():
        anual = 12 * proyeccion.ingresos[-1]
        valores = [anual * multiplo * PARTICIPACION for multiplo in MULTIPLOS]
        veces = [valor / INVERSION for valor in valores]
        tasas = [vez ** (1 / 3) - 1 for vez in veces]
        meses = [proyeccion.mes_ingreso_anualizado(recupera[m]) for m in reversed(MULTIPLOS)]
        if meses[0] is None:
            cuando = "no dentro de 36 meses"
        elif meses[1] is None:
            cuando = f"{mes(meses[0])} solo con el múltiplo alto"
        else:
            cuando = f"entre el mes {meses[0]} y el mes {meses[1]}"
        retorno.append([
            nombre, usd(anual / 1000) + " mil",
            f"{usd(anual * MULTIPLOS[0] / 1e6, 1)} a {usd(anual * MULTIPLOS[1] / 1e6, 1)} millones",
            f"{usd(valores[0] / 1000)} a {usd(valores[1] / 1000)} mil",
            f"{num(veces[0], 1)} a {num(veces[1], 1)} veces",
            f"{pct(tasas[0])} a {pct(tasas[1])}", cuando])
    agregar(f"""
<div class="junto">
<h2>9. Cuándo recuperaría su dinero un inversionista</h2>
<p>En una empresa de esta etapa el inversionista no recupera con utilidades sino vendiendo su
parte, en una ronda posterior o en la venta de la empresa. Sigo el ejemplo del plan de negocios:
{usd(INVERSION)} por el {pct(PARTICIPACION, 1)}, y una empresa que vale entre
{MULTIPLOS[0]} y {MULTIPLOS[1]} veces su ingreso anualizado.</p>
{tabla(["Escenario", "Ingreso anualizado, año 3", "Valor de la empresa",
        "Valor del 12,5 %", "Sobre lo invertido", "Retorno anual",
        "Su parte vale lo invertido"], retorno)}
</div>
<ul>
  <li><strong>Umbral.</strong> Su parte vale lo que invirtió cuando la empresa vale
  US$2 millones: un ingreso anualizado de {usd(recupera[MULTIPLOS[1]])} a
  {usd(recupera[MULTIPLOS[0]])}, es decir entre
  {num(recupera[MULTIPLOS[1]] / ingreso_anual_prof)} y
  {num(recupera[MULTIPLOS[0]] / ingreso_anual_prof)} profesionales pagando.</li>
  <li><strong>Frente al plan de negocios.</strong> Ese plan muestra {MEMO_BASE["multiplo"]}
  veces en el caso base. Con el precio de mercado ese múltiplo baja a menos de la mitad.</li>
  <li><strong>Por utilidades no se recupera en tres años.</strong> Con los gastos del plan de
  negocios el caso base no llega a tener utilidades en el período; con el gasto congelado, el
  resultado del año 3 es de {usd(base_austero.anual(base_austero.resultado, 3))}.</li>
  <li><strong>Lo que este cálculo no incluye.</strong> Es valor en papel, no caja: solo se
  convierte en dinero si alguien compra. No considera dilución, y si los gastos del plan de
  negocios se mantienen haría falta más capital, lo que diluye a todos.</li>
</ul>
""")

    # --------------------------------------------------------------------- riesgos
    agregar(f"""
<h2>10. Lo que puede cambiar estas cifras</h2>
<ol>
  <li><strong>La transcripción después del 26 de febrero de 2027.</strong> La propuesta solo
  funciona con transcripción barata. Si el producto exige el modelo sucesor en vivo, la hora
  nos cuesta {usd(costo_hora_vivo, 2)} y la vendemos a {usd(HORA_ADICIONAL, 2)}: perdemos
  plata. Probar la transcripción por tramos con el modelo barato es la validación técnica más
  urgente.</li>
  <li><strong>El uso real.</strong> Las {HORAS_PROMEDIO} horas por profesional son un
  supuesto. Con 25 horas el ingreso por profesional baja a
  {usd(float(cobro_propuesta(25)))}; con 100 sube a {usd(float(cobro_propuesta(100)))}.</li>
  <li><strong>La disposición a pagar.</strong> No hay datos chilenos más allá de los precios
  publicados por dos competidores.</li>
  <li><strong>El costo extrapolado.</strong> Sale de una sola consulta de 6 minutos.</li>
  <li><strong>El tipo de cambio.</strong> Cobraríamos en pesos y pagamos los modelos en
  dólares. Las cifras usan un dólar a CLP {num(CLP_POR_USD)}.</li>
  <li><strong>La calidad.</strong> En la prueba hubo frases mal transcritas. El aviso las
  detecta, pero el profesional todavía debe corregirlas en la nota.</li>
</ol>

<h2>11. Lo que tenemos que decidir</h2>
<ol>
  <li><strong>Estructura.</strong> ¿Cobramos por profesional con horas incluidas, o
  mantenemos el precio por consulta del plan de negocios?</li>
  <li><strong>Precio de entrada.</strong> ¿{usd(BASE_PROFESIONAL)} con {HORAS_INCLUIDAS}
  horas, o paridad con Noa en US$39 con 40 horas?</li>
  <li><strong>A quién le vendemos primero.</strong> ¿Clínicas grandes con contrato por años, o
  integradores? Venderle a clínicas chicas una por una no se paga.</li>
  <li><strong>Gasto o monto.</strong> ¿Ajustamos el plan de gastos del año 3 a las ventas, o
  levantamos más de {usd(INVERSION)}?</li>
  <li><strong>El plan de negocios.</strong> Sus proyecciones suponen US$0,75 a US$0,90 por
  consulta. Si adoptamos el precio de mercado hay que actualizarlo antes de mostrarlo: el
  ingreso anualizado del caso base al año 3 pasaría de US$1,62 millones a
  {usd(12 * base.ingresos[-1] / 1e6, 2)} millones. No lo he modificado.</li>
</ol>
""")

    # ---------------------------------------------------------------------- anexo
    supuestos = [
        ["Duración de una consulta", f"{MINUTOS_CONSULTA} minutos", "Plan de negocios"],
        ["Uso por profesional activo", f"{HORAS_PROMEDIO} horas al mes "
         f"({num(CONSULTAS_PROMEDIO)} consultas)", "Supuesto"],
        ["Profesionales por clínica", str(PROFESIONALES_POR_CLINICA),
         "Plan de negocios: 5 a 8"],
        ["Transcripción", f"{usd(ASR_POR_MINUTO[ASR_PLAN], 4)} por minuto", "Precio de lista"],
        ["Extracción, aviso, nota e informe",
         f"{usd(LLM_FIJO, 3)} por consulta más {usd(LLM_POR_MINUTO, 4)} por minuto",
         "Medido y extrapolado"],
        ["Adopción", "Consultas al mes al cierre de cada año: "
         + "; ".join(f"{n.lower()} {num(m[0])}, {num(m[1])} y {num(m[2])}"
                     for n, m in ESCENARIOS.items()), "Plan de negocios"],
        ["Inicio de ventas", f"Mes {MESES_SIN_VENTAS + 1}", "Plan de negocios"],
        ["Gasto operacional", "Al mes: " + "; ".join(
            f"{usd(g)} en el año {a}" for a, g in enumerate(GASTO_MEMO, 1)), "Plan de negocios"],
        ["Contrato por años", "; ".join(
            f"{p} profesionales, {usd(i)} de instalación y {usd(c)} al mes"
            for p, (i, c) in COBROS_CLINICA.items()), "Supuesto sin validar"],
        ["Ingreso por profesional", "Todos usan el promedio. Con usos dispares el ingreso "
         "real sería algo mayor, porque el uso sobre 20 horas se cobra", "Simplificación"],
        ["Integradores", "No están en las proyecciones", "Simplificación"],
    ]
    fuentes = [
        ("Noa Notes, Chile", "https://noa.ai/es-cl/"),
        ("Telsalud, precios", "https://telsalud.cl/precios"),
        ("Doctoralia Pro Chile", "https://pro.doctoralia.cl/precios"),
        ("Medynota", "https://medynota.com/"),
        ("Huli", "https://www.hulipractice.com/mx/productos/notas-clinicas-ia"),
        ("AMIA", "https://amiahealthtech.io/comparar/ia-para-notas-clinicas-en-espanol"),
        ("Medwyn", "https://medwyn.ai/"),
        ("Freed", "https://www.getfreed.ai/pricing"),
        ("AWS HealthScribe", "https://aws.amazon.com/healthscribe/pricing/"),
        ("Amazon Connect Health", "https://aws.amazon.com/health/connect-health/pricing/"),
        ("Corti", "https://www.corti.ai/pricing"),
        ("Estimaciones de escribas en EE. UU.", "https://www.commure.com/blog-scribe/scribe-pricing"),
    ]
    enlaces = "".join(f'<li>{nombre}: <a href="{url}">{url}</a></li>' for nombre, url in fuentes)
    agregar(f"""
<h2>Anexo: supuestos del modelo y fuentes</h2>
{tabla(["Supuesto", "Valor", "Origen"], supuestos, texto=3)}
<p>Las cifras de este documento salen de <code>docs/precios/generar_documento.py</code>. Para
probar otro precio u otro supuesto se cambia el valor en la primera sección de ese archivo y
se vuelve a generar.</p>
<h3>Fuentes</h3>
<ul class="fuentes">
  {enlaces}
  <li>Costos y mediciones propias: <code>docs/costos-y-precios.md</code> y los informes en
  <code>.demo/measurements/</code>.</li>
  <li>Plan de negocios para inversionistas (adopción, gastos y financiamiento):
  <code>docs/investor/percival-investment-memo.pdf</code> (julio de 2026).</li>
  <li>Denia: <code>docs/competitor-analysis-denia-health.md</code>.</li>
</ul>
""")

    cuerpo = "\n".join(partes)
    return (
        '<!DOCTYPE html>\n<html lang="es">\n<head>\n<meta charset="utf-8">\n'
        "<title>Percival: precios y proyecciones</title>\n"
        f"<style>{ESTILO}</style>\n</head>\n<body>\n{cuerpo}\n</body>\n</html>\n"
    )


def imprimir_pdf() -> None:
    candidatos = [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    ]
    navegador = next((ruta for ruta in candidatos if ruta.exists()), None)
    if navegador is None:
        sys.exit("No encontré Chrome ni Edge; abre el HTML e imprímelo como PDF.")
    subprocess.run(
        [str(navegador), "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
         f"--print-to-pdf={SALIDA_PDF}", SALIDA_HTML.as_uri()],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120,
    )
    print("PDF:", SALIDA_PDF)


def resumen_en_consola() -> None:
    """Las cifras principales, para revisarlas sin abrir el documento."""
    print(f"costo por consulta de {MINUTOS_CONSULTA} min: {COSTO_CONSULTA:.4f}"
          f" | por hora: {COSTO_HORA:.3f}")
    print(f"profesional: ingreso {INGRESO_PROFESIONAL:.2f}, margen {MARGEN_PROFESIONAL:.2f}"
          f" | clínica: ingreso {INGRESO_CLINICA:.0f}, margen {MARGEN_CLINICA:.1f}")
    for gasto in GASTO_MEMO:
        print(f"equilibrio con gasto {gasto}: {clinicas_equilibrio(gasto):.1f} clínicas"
              f" | a precio por consulta: "
              f"{clinicas_equilibrio(gasto, MARGEN_CLINICA_CONSULTA):.1f}")
    for nombre, metas in ESCENARIOS.items():
        p = proyectar(metas)
        anos = [round(p.anual(p.resultado, a) / 1000, 1) for a in (1, 2, 3)]
        print(f"{nombre}: consultas/año {[round(p.anual(p.consultas, a)) for a in (1, 2, 3)]}"
              f" | ingreso mes 36 {p.ingresos[-1]:.0f} | resultado anual (miles) {anos}"
              f" | caja final {p.caja[-1]:.0f} | sin caja: {p.mes_sin_caja()}"
              f" | equilibrio: {p.mes_equilibrio()}")
    austero = proyectar(ESCENARIOS["Base"], gasto=GASTO_AUSTERO)
    print(f"base austero: equilibrio {austero.mes_equilibrio()}, caja mínima "
          f"{min(austero.caja):.0f}, resultado año 3 {austero.anual(austero.resultado, 3):.0f}")


def main() -> None:
    SALIDA_HTML.write_text(construir(), encoding="utf-8")
    print("HTML:", SALIDA_HTML)
    resumen_en_consola()
    if "--pdf" in sys.argv[1:]:
        imprimir_pdf()


if __name__ == "__main__":
    main()
