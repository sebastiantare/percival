# Guion de la demostración de Percival

Para quien presenta Percival a clínicas y médicos con el notebook propio.
La demostración corre completa en este computador: la página
`web/consulta.html` usa la misma API que usaría el software de una clínica.

---

## 1. Antes de la reunión

**El día anterior**

- [ ] Ensaye una vez completa (unos 6 minutos) y una vez acelerada:
      `http://127.0.0.1:8041/consulta.html?auto=1&speed=4` recorre todo sin clics.
- [ ] Use **Microsoft Edge**: trae voces chilenas (Lorenzo para el profesional,
      Catalina para la paciente). Necesitan internet; sin conexión el diálogo
      avanza en silencio, al ritmo de lectura, y la demostración funciona igual.

**30 minutos antes**

- [ ] Notebook enchufado, volumen al 60 %, notificaciones silenciadas
      (Windows: «No molestar»).
- [ ] En una ventana de PowerShell, en la carpeta del proyecto:

      powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 up

      Tarda menos de un minuto y abre el navegador. Debe terminar con
      `[demo] ready (scripted mode)`.
- [ ] En la página: aparece la franja amarilla «Demostración con contenido
      simulado» y, bajo «Audio de la consulta», el texto «Reproducir el diálogo
      con voz sintética (es-CL, dos voces)».
- [ ] Zoom del navegador al 100 % (Ctrl+0) y pantalla completa (F11).
      La página está diseñada para 1366×768 y 1920×1080.
- [ ] Si ya ensayó en esa ventana, presione «Reiniciar demostración».

---

## 2. Paso a paso: qué hacer y qué decir

Frases sugeridas, breves. No hace falta decirlas textuales.

### 1 · Nueva consulta

- **Haga:** muestre el nombre del profesional y la casilla «El paciente
  autorizó la grabación».
- **Diga:** «Percival se conecta al software que la clínica ya usa. Esta es una
  pantalla de demostración. Antes de grabar, el profesional confirma el
  consentimiento del paciente; sin esa confirmación Percival no acepta el audio.»
- **Opcional (convence mucho):** presione «Iniciar consulta» *sin* marcar la
  casilla. Percival rechaza el audio y la página lo explica. Marque la casilla y
  presione «Iniciar consulta» de nuevo.

### 2 · Consulta en curso

- **Haga:** deje correr el diálogo (1 min 40 s). Al terminar, el botón
  «Terminar consulta» se destaca: presiónelo.
- **Diga:** «Cada frase aparece transcrita apenas se dice. Fíjense en la
  marca "audio poco claro": Percival avisa cuando no está seguro de lo que
  escuchó.» Mientras el diálogo corre, puede explicar el problema que resuelve:
  el tiempo que el médico pasa escribiendo la ficha.
- Al terminar, la columna izquierda muestra cómo se prepara la documentación;
  en pocos segundos pasa sola a «Datos clínicos».

### 3 · Datos clínicos (el momento central)

- **Haga:** haga clic en **«Penicilina (reacción: ronchas)»**. La frase de la
  conversación de la que proviene se ilumina en amarillo, con las palabras
  marcadas.
- **Diga:** «Nada de lo que escribe Percival queda sin respaldo: cada dato
  indica en qué momento de la conversación se dijo. El médico puede comprobarlo
  con un clic.»
- **Haga:** clic en **«Niega fiebre»**: aparece como *Negado* y con *Revisar*.
  **Diga:** «Lo negado se registra como negado. Y como esa frase se escuchó con
  poca claridad, Percival pide revisarla.»
- **Haga:** clic en **«Sospecha de infección por Helicobacter»** → *Revisar*:
  «El sistema tiene baja seguridad sobre este dato».
- **Opcional:** clic en una frase de la conversación, a la derecha: se marcan
  los datos que salieron de ella.
- **Diga, si preguntan por diagnósticos:** «La impresión diagnóstica es la que
  planteó el médico en la consulta. Percival no diagnostica.»

### 4 · Nota clínica

- **Haga:** «Ver nota clínica». Muestre el aviso «Revise antes de firmar» y use
  «Ver origen» en una sección.
- **Diga:** «La nota se redacta a partir de los datos clínicos, no directamente
  del audio, y cada sección conserva su origen.»
- **Haga:** «Editar» en *Plan*, agregue una frase (por ejemplo «Se entregan las
  indicaciones por escrito.»), «Guardar cambios». La sección queda marcada como
  *Editado por el profesional* y la nota pasa a la versión 2.
- **Haga:** «Firmar nota» → «Firmar ahora».
- **Diga:** «Una vez firmada, la nota queda cerrada. Una corrección posterior
  se agrega como adenda, sin tocar lo firmado, y todo queda registrado.»

### 5 · Informe de la clínica

- **Haga:** «Ver informe de la clínica».
- **Diga:** «Cada clínica tiene su propio formulario. Se registra una vez y
  Percival entrega cada consulta en ese formato.» Señale un campo **Sin dato**:
  «Si algo no se dijo, el campo queda vacío y se explica por qué; Percival no
  rellena.» Señale *Otros diagnósticos*: quedó vacío porque el único dato
  disponible está marcado para revisar.
- **Haga:** cambie a «Formato SOAP estándar» y vuelva. «La misma consulta, en
  cualquier formato.» «Imprimir informe» entrega una hoja limpia (incluye la
  advertencia de contenido simulado).

### 6 · Detalles técnicos (solo si el público es técnico)

Botón «Detalles técnicos», arriba a la derecha: qué modelo produjo cada
resultado, tiempos de cada etapa, costo estimado y el registro de auditoría de
la sesión. En esta demostración todos los modelos dicen `fake` y el costo es
cero: es coherente con la franja amarilla.

### Para empezar de nuevo

«Reiniciar demostración», arriba a la derecha, deja una consulta nueva.

---

## 3. «¿Esto es real?» — cómo responder con honestidad

Responda sin rodeos. Una forma de decirlo:

> «La plataforma es real y es la que están viendo: la conexión con el software
> de la clínica, el audio, el consentimiento, el vínculo de cada dato con lo
> dicho, la revisión, las versiones, la firma, la auditoría y el formato propio
> de la clínica. Lo que está simulado es el contenido: esta consulta, su
> transcripción, los datos y la nota están preescritos, como dice la franja
> amarilla. Todavía no hemos medido la precisión con modelos reales en
> consultas reales; ese es el paso siguiente, y nos gustaría hacerlo con
> grabaciones de su clínica.»

**No afirme:**

- cifras de precisión, de ahorro de tiempo ni de costo por consulta con
  modelos reales (no se han medido);
- que Percival identifica quién habla (no lo hace: la conversación aparece sin
  hablantes);
- que sugiere diagnósticos o códigos CIE-10 (no está construido);
- que el audio se borra, salvo que lo muestre en «Detalles técnicos»: el
  registro de auditoría de la sesión incluye `session.audio_discarded` cuando el
  servicio lo eliminó.

Si preguntan por qué el micrófono está desactivado: en esta demostración el
sistema devolvería la misma consulta preescrita sin importar lo que se diga, así
que usar el micrófono sería engañoso.

---

## 4. Cambiar a modo real (cuando haya crédito)

1. La cuenta de OpenAI del archivo `.env` debe tener crédito. El `.env` ya
   apunta el análisis a los modelos de texto de OpenAI (ver
   `docs/deploy-runbook.md`, sección 9); la transcripción usa los modelos del
   catálogo (`whisper-1` para archivos, `gpt-4o-mini-transcribe` en vivo).
2. Pruebe cada modelo una vez (cuesta unos centavos):

       .venv\Scripts\python.exe scripts\smoke_models.py --all

3. Inicie en modo real:

       powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 up -Mode real

4. En la página se habilitan **Micrófono** (en vivo) y **Archivo de audio**; si
   existe `web/assets/consulta-ejemplo.wav`, también **Grabación de ejemplo**.
   El navegador pedirá permiso para el micrófono la primera vez.
5. La franja amarilla desaparece solo si **todos** los resultados vienen de
   modelos reales. Si aparece en modo real, algún resultado vino de un modelo de
   prueba: revise «Detalles técnicos».
6. Cada consulta tiene costo; el estimado aparece en «Detalles técnicos».
7. Las primeras corridas reales pueden fallar. La página explica cada falla en
   español y deja el código del error en «Detalles técnicos». Ensaye en modo
   real **antes** de mostrarlo a un cliente.

Para volver al modo simulado: `scripts\demo.ps1 up` (sin `-Mode`) y recargue la
página.

---

## 5. Si algo falla en plena demostración

| Lo que ve | Qué hacer |
| --- | --- |
| «No hay conexión con Percival» | En PowerShell: `scripts\demo.ps1 status`. Si algo no corre, `scripts\demo.ps1 up` y recargue la página (F5). |
| «Está tardando más de lo habitual» en *Datos clínicos* | El servicio de procesamiento puede estar detenido. Ejecute `scripts\demo.ps1 up` (reinicia todo); la página sigue esperando y continúa sola cuando vuelve. |
| No se escucha la voz | Siga: el diálogo avanza en silencio. Revise el volumen o la conexión a internet (las voces de Edge son en línea). |
| «Percival no aceptó el audio: falta el consentimiento» | Es el comportamiento esperado sin la casilla marcada: márquela e inicie de nuevo. |
| El micrófono no funciona (modo real) | Permita el micrófono en el navegador (ícono a la izquierda de la dirección) y elija el dispositivo correcto en Windows. |
| Falla en modo real («límite de uso o falta de crédito», etc.) | Explique que es un servicio externo y pase al modo simulado: `scripts\demo.ps1 up` y F5. |
| Cualquier otra cosa | «Reiniciar demostración». Si no basta: `scripts\demo.ps1 down`, luego `up`. |

Los registros quedan en `.demo\logs\` (api, worker, web).

---

## 6. Al terminar

    powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 down

Detiene la API, el procesamiento y la página. La base de datos local queda
corriendo (`scripts\devstack.ps1 down` la detiene). El cliente de
demostración y su formato se reutilizan la próxima vez.
