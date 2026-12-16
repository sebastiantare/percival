# Percival — modelos, costos y precios

26 de noviembre de 2026. Resume qué modelos usa Percival hoy, cuánto cuesta
correrlo y qué precios y planes se proponen para clínicas.

> Actualización del 29 de noviembre: los precios y planes de las secciones 6 y
> 7 se escribieron antes de revisar lo que cobra la competencia en Chile. La
> propuesta revisada, con comparativas y proyecciones, está en
> `docs/precios/percival-precios-y-proyecciones.pdf`. Los costos de las
> secciones 2 a 5 siguen vigentes.

Todas las cifras son estimaciones en dólares a precios de lista de los
proveedores, sin impuestos ni descuentos. Los costos por consulta de 30
minutos están extrapolados de una consulta real de 6 minutos; todavía no se
ha medido ninguna de 30.

## 1. En una línea

Una consulta de 30 minutos cuesta hoy cerca de **US$0,16** en modelos. Se
propone cobrar **US$0,75 por consulta, bajando hasta US$0,50 por volumen**,
en planes mensuales por clínica. El margen depende de una sola cosa: que la
transcripción siga costando menos de medio centavo por minuto después del
26 de febrero de 2027.

## 2. Modelos en uso

| Etapa | Modelo hoy | Precio de lista | Qué pasa después |
| --- | --- | --- | --- |
| Transcripción en vivo (micrófono) | `gpt-4o-mini-transcribe` | US$0,003 por minuto | Se retira el 2027-02-26. Sucesor en vivo: `gpt-live-transcribe`, US$0,017 por minuto |
| Transcripción de audio subido | `whisper-1` | US$0,006 por minuto | Se retira el 2027-02-26. Sucesor: `gpt-transcribe`, US$0,0045 por minuto |
| Extracción de datos clínicos | `gpt-6.2-sol` | US$2 por millón de tokens de entrada, US$10 de salida | — |
| Aviso de frases por confirmar, nota e informe | `gpt-6-luna` | US$0,10 por millón de entrada, US$0,50 de salida | — |
| Pre-diagnóstico | No construido | — | — |

- Cada modelo se elige por configuración, sin tocar código.
- La primera prueba corre solo con OpenAI. Los modelos Claude equivalentes
  (Haiku 5.5 y Sonnet 5.5) tienen el mismo precio de lista, así que cambiar
  de proveedor no mueve estas estimaciones.

## 3. Lo que se midió

Consulta real de 6 minutos 17 segundos, por micrófono, el 26 de noviembre:

| Etapa | Costo estimado |
| --- | --- |
| Transcripción en vivo | US$0,0189 |
| Extracción | US$0,0227 |
| Aviso de frases por confirmar | US$0,0015 |
| Nota | US$0,0008 |
| Informe de la clínica | US$0,0006 |
| **Total** | **US$0,0445** |

La nota estuvo lista unos 40 segundos después de terminar la consulta. Una
consulta sintética de 105 segundos, subida como archivo, costó US$0,027.

## 4. Costo por consulta de 30 minutos

| Escenario | Transcripción | Extracción, aviso, nota e informe | Total |
| --- | --- | --- | --- |
| Hoy, en vivo | US$0,09 | US$0,065 | **US$0,16** |
| Modelo sucesor, audio subido al terminar | US$0,135 | US$0,065 | **US$0,20** |
| Modelo sucesor, en vivo | US$0,51 | US$0,065 | **US$0,58** |

La transcripción crece en línea recta con los minutos. Los US$0,065 del
resto son una estimación, con un rango de US$0,05 a US$0,08.

## 5. Costo mensual por médico

Consultas de 30 minutos; un mes de 22 días hábiles.

| Volumen | Hoy, en vivo | Sucesor, audio subido | Sucesor, en vivo |
| --- | --- | --- | --- |
| 25 al mes | US$4 | US$5 | US$14 |
| 25 a la semana (108 al mes) | US$17 | US$22 | US$62 |
| 25 al día (550 al mes) | US$85 | US$110 | US$316 |

Costos fijos aparte: entre US$5 y US$10 al mes (el servidor ya es de la
empresa; el gasto es el respaldo externo). No incluye reintentos, regenerar una ficha,
informes adicionales por consulta ni pre-diagnóstico.

## 6. Precios

- **Unidad de cobro:** la consulta completada de hasta 30 minutos. Cada 30
  minutos adicionales cuentan como otra consulta, porque el costo depende de
  los minutos.
- **Precio de lista:** US$0,75 por consulta, el mismo del memo de inversión.
- **Por volumen:** hasta US$0,50.
- **Referencia de mercado:** el competidor analizado (Denia) vende 80
  consultas por unos US$30, es decir US$0,37 por consulta, directo al médico.

Margen sobre el costo de modelos, según precio y escenario:

| Precio por consulta | Hoy (US$0,16) | Sucesor barato (US$0,20) | Sucesor en vivo (US$0,58) |
| --- | --- | --- | --- |
| US$0,75 | 79 % | 73 % | 23 % |
| US$0,60 | 73 % | 67 % | 3 % |
| US$0,50 | 68 % | 60 % | −16 % |

## 7. Planes mensuales propuestos para clínicas

Cifras ilustrativas, para validar en el piloto.

| Plan | Consultas incluidas | Precio mensual | Por consulta | Margen (costo US$0,20) |
| --- | --- | --- | --- | --- |
| Inicio | 200 | US$150 | US$0,75 | 73 % |
| Clínica | 1.000 | US$600 | US$0,60 | 67 % |
| Red | 5.000 | US$2.500 | US$0,50 | 60 % |

- **Excedente:** a la tarifa por consulta del plan.
- **Formatos propios de la clínica:** el primero incluido; cada formato
  adicional con un cobro único de implementación.
- **Transcripción en vivo:** incluida solo si se logra con el modelo barato;
  si exige el modelo en vivo sucesor, adicional de unos US$0,40 por consulta.
- **Pre-diagnóstico:** adicional por consulta cuando exista.
- **Piloto:** 30 días o 100 consultas sin costo, para medir costo real y
  tiempo ahorrado en esa clínica.

No se propone tarifa plana por médico: el costo crece con los minutos y hoy
Percival identifica a la clínica, no a cada profesional.

## 8. Riesgos y decisiones pendientes

1. **Transcripción después del 2027-02-26.** Los dos modelos de voz actuales
   se retiran ese día. Hay que probar la transcripción casi en vivo con el
   modelo barato, o vender la transcripción en vivo como adicional.
2. **Disposición a pagar.** No hay datos del mercado chileno; los precios de
   este documento son una propuesta para probar en el piloto.
3. **Estimaciones extrapoladas.** Falta medir una consulta real de 30
   minutos.
4. **Calidad de la transcripción.** En la prueba hubo frases mal
   transcritas; el aviso de frases por confirmar las detecta, pero el
   profesional todavía debe corregirlas en la nota.
5. **Audio.** Hoy se borra al terminar la transcripción. Guardarlo en el
   servidor, para volver a escucharlo, es una decisión legal y de producto
   aún abierta.

## Fuentes

- Precios de los modelos: `src/percival/aimodels/default_models.toml`.
- Mediciones del 26 de noviembre: informes en `.demo/measurements/`,
  generados con `scripts/measure_consultation.py`.
- Costos fijos y comparación con Claude: `docs/percival-decision-brief.md`.
- Competidor: `docs/competitor-analysis-denia-health.md`.
