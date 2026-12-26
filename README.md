# java-cognitive-refactor

> [!IMPORTANT]
> **No se aceptan pull requests.** Este repositorio es el código de un Trabajo Fin de Máster y su autor debe desarrollarlo por su cuenta, así que no se revisará ni se integrará ninguna contribución externa. Los pull requests están restringidos al autor. Las issues están abiertas para consultar el estado del trabajo.
>
> **Pull requests are not accepted.** This repository is a Master's thesis project that its author must complete on their own, so external contributions will not be reviewed or merged.

Sistema que detecta métodos Java con **complejidad cognitiva (CC)** excesiva y aplica sobre ellos técnicas de refactorización de forma automática para reducirla. El flujo completo funciona en dos fases:

1. **Detección y clasificación.** Un analizador AST local (JavaParser) escanea los proyectos de `projects/`, detecta los métodos con `cognitive_complexity > CC_THRESHOLD` y extrae sus métricas estructurales. Sobre esas métricas, un clasificador determinista (`metrics_classifier.py`) asigna a cada método hasta **dos técnicas de refactorización candidatas** (sin leer el código fuente).
2. **Refactorización con LLM.** Para cada método con técnicas candidatas, un LLM genera una versión refactorizada por técnica. Se mide cada candidato insertado en su fichero y solo se aplica, en una **copia de trabajo** (`out/`), el que mejora el método original. Los proyectos originales no se tocan. Cada intento queda registrado en `data/refactor_log.jsonl`, que permite reanudar ejecuciones y generar un **dataset de entrenamiento** para modelos ML que predigan la técnica adecuada.

![Diagrama de flujo del sistema: análisis y detección de métodos complejos, clasificación por heurístico de las técnicas candidatas y bucle de refactorización con LLM por método del dataset; el registro de refactorizaciones alimenta el dataset de entrenamiento.](docs/images/pipeline.png)

## Complejidad cognitiva local

La métrica `cognitive_complexity` se calcula **100 % local** (sin SonarQube), replicando la implementación de referencia de SonarSource —`org.sonar.java.ast.visitors.CognitiveComplexityVisitor` de [sonar-java](https://github.com/SonarSource/sonar-java)— y no solo la especificación, para que los valores coincidan con los que reporta la regla `java:S3776` de SonarQube.

- **Implementación:** `ast-analyzer/src/main/java/com/tfm/astanalyzer/CognitiveComplexityVisitor.java` (visitante del AST con entry point `computeComplexity`).
- **Integración:** la usa `ASTAnalyzer.analyzeMethod`; aparece como campo `cognitive_complexity` en los modos por línea/signatura y en `scan`.
- **Exclusiones:** para replicar la regla `java:S3776` no se reportan los métodos declarados en clases anónimas o locales (su complejidad se contabiliza dentro del método contenedor) ni los métodos `equals`/`hashCode` ([SONARJAVA-4335](https://github.com/SonarSource/sonar-java/commit/85a99860ef908cb028fbbce48b3c31fe6acd41db)).
- **Validación:** la implementación se contrastó con los valores reales de SonarQube para `fastjson` y coincide al **100 %** sobre la misma revisión del código (las discrepancias iniciales provenían de mezclar revisiones distintas de ese proyecto, no del algoritmo).
- **Sintaxis admitida:** hasta Java 17 (`record`, `switch` con flechas, `instanceof` con patrón, text blocks, `sealed`). Una *switch expression* no suma CC por sí misma, porque `S3776` tampoco la cuenta: solo suma lo que contiene. Detalles en [docs/ast-metrics.md](docs/ast-metrics.md#sintaxis-admitida).
- **Uso del analizador:** lo invoca `lib/ast_analyzer.py` (`scan_project_complex_methods`) desde `main.py` y `refactor_loop.py`.

## Requisitos

- **Python 3.10+** con las dependencias de `requirements.txt`:
  ```bash
  pip install -r requirements.txt
  ```
- **JDK 17+ y Maven 3.x** para compilar el analizador (para ejecutarlo basta un JRE 17+).
- **git** (copias de trabajo y trazabilidad de cambios).
- Un **LLM** accesible mediante API compatible con OpenAI (`/chat/completions`): OpenAI, OpenRouter, Ollama, etc.

## Compilación del analizador

El JAR no se versiona. Se genera con Maven, desde la raíz del repositorio (el comando es el mismo en Windows, Linux y macOS):

```bash
mvn -f ast-analyzer/pom.xml package
```

Queda en `ast-analyzer/ast-analyzer.jar`. Hay que repetirlo cada vez que cambie el código de `ast-analyzer/`.

## Configuración

Copia `.env.example` a `.env` y rellena, al menos, `LLM_API_KEY`. Los valores por defecto son los de los experimentos, así que solo hace falta definir lo que quieras cambiar. Las rutas relativas parten de la raíz del repositorio y todos los scripts se pueden lanzar desde cualquier directorio.

Con otro proveedor cambia también `LLM_BASE_URL` y `LLM_MODEL`, y deja `LLM_REASONING_EFFORT` vacío si el modelo no lo admite.

| Variable | Por defecto | Qué controla |
|---|---|---|
| `PROJECTS_DIR` | `projects` | Proyectos a analizar (una carpeta por proyecto) |
| `DATA_DIR` | `data` | Datasets y logs |
| `WORK_DIR` | `out` | Copias de trabajo del refactor |
| `CLASSIFIED_DATASET` | `analysis/output/aggregated_method_data_metrics_labels.csv` | Dataset con las técnicas recomendadas: lo escribe `metrics_classifier.py` y lo lee el bucle |
| `CC_THRESHOLD` | `15` | Complejidad cognitiva a partir de la cual un método entra en el dataset |
| `REFACTOR_CYCLO_PENALTY` | `1` | λ: penalización por cada punto de ciclomática añadido |
| `REFACTOR_MAX_CYCLO_DELTA_PCT` | `0` | Aumento máximo de ciclomática de un candidato, en % (0 = sin límite) |
| `REFACTOR_SEED` | `42` | Semilla de los desempates |
| `REFACTOR_MODE` | `batch` | `batch` (varios métodos por petición) o `stream` (una petición por método y técnica) |
| `REFACTOR_STRATEGY` | `recommended` | `recommended` (el LLM aplica las técnicas recomendadas) o `baseline` (elige él cómo refactorizar, con el mismo número de candidatos) o `combined` (un candidato con varias técnicas) |
| `REFACTOR_MAX_STEPS` | `1` | Refactors encadenados por método: con más de 1, sigue mientras quede código con CC > `CC_THRESHOLD` y mejore. Con `combined`, transformaciones de su única petición |
| `REFACTOR_LLM_CONCURRENCY` | `1` | Peticiones simultáneas al LLM dentro de un proyecto (con `run_parallel.py`, por worker) |
| `REFACTOR_MAX_TOKENS` | `300000` | Límite de tokens de salida de una petición individual |
| `REFACTOR_STREAM_TIMEOUT` | `1800` | Segundos máximos de una petición individual |
| `REFACTOR_BATCH_MAX_TOKENS` | `300000` | Límite de tokens de salida de un lote |
| `REFACTOR_BATCH_TIMEOUT` | `600` | Segundos mínimos que se conceden a un lote (crece con su tamaño) |
| `REFACTOR_BATCH_RETRIES` | `2` | Reintentos de cada técnica rechazada, con el error exacto (en los dos modos) |
| `REFACTOR_STREAM_FALLBACK` | `1` | Último intento individual de lo que sigue fallando tras los reintentos del lote |
| `REFACTOR_BATCH_MAX_METHODS` | `3` | Métodos por lote |
| `REFACTOR_BATCH_OUTPUT_BUDGET` | `6000` | Tokens de salida estimados por lote: si se superan, el lote se divide |
| `REFACTOR_RUN_TESTS` | `never` | Experimental: ejecuta la suite del proyecto antes y después. `never`, `auto` (si tiene tests) o `always` |
| `SHOW_TERMINAL` | `0` | Con `1`, abre una consola aparte con el progreso del bucle |
| `LLM_BASE_URL` | `https://opencode.ai/zen/go/v1` | URL base de la API |
| `LLM_API_KEY` | (vacío) | Clave de la API (no hace falta con un servidor local como Ollama) |
| `LLM_MODEL` | `deepseek-v4.1-flash` | Modelo |
| `LLM_TEMPERATURE` | `0.2` | Temperatura |
| `LLM_MAX_TOKENS` | `300000` | Límite de tokens de salida cuando la petición no fija otro |
| `LLM_TIMEOUT` | `120` | Segundos máximos de una petición sin streaming |
| `LLM_STALL_TIMEOUT` | `120` | Segundos sin recibir datos tras los que se corta una respuesta en streaming |
| `LLM_REASONING_EFFORT` | `low` | Esfuerzo de razonamiento (vacío = no se envía; hay modelos que no lo admiten) |
| `OPENCODE_SESSION_ID` | (vacío) | Identificador de sesión de OpenCode (vacío = se genera y se guarda en `DATA_DIR`) |

La tabla sale de `lib/config.py`, donde se define cada variable una sola vez (`python -m lib.config` la imprime). La suite comprueba que esta tabla y `.env.example` están al día.

### Criterio de aceptación de candidatos

De las versiones generadas para un método se elige la de mayor score, con penalización del aumento de complejidad ciclomática:

```
S = ΔCC − λ·max(0, ΔCyclo)
```

con `ΔCC = CC_base − CC_candidato` y `ΔCyclo = Cyclo_candidato − Cyclo_base`. Solo se aplica (y se commitea en la copia de trabajo) el candidato con `S > 0`; en caso contrario se mantiene el método original. Empates → menor ciclomática; después → al azar, con un generador que depende solo de `REFACTOR_SEED` y del método. La CC/ciclomática del candidato es siempre **total = método principal + métodos nuevos que añade**, sea cual sea la técnica, para que mover lógica a otros métodos no reduzca la CC artificialmente.

### Validación de candidatos

Cada respuesta del LLM pasa por estos filtros, en este orden. El motivo de cada descarte queda en el log.

1. **Respuesta completa.** Si llega cortada por el límite de tokens o por tiempo, es un error de la llamada. En batch se divide el lote y se repite.
2. **Salida no vacía** y con aspecto de método Java. En las peticiones de código suelto se quitan antes los *fences* de Markdown (` ``` `) que envuelvan la respuesta. En las que piden JSON (lotes y Extract Method) no: si el código los lleva dentro, no pasa el filtro siguiente. En ningún caso se corrige el código.
3. **Parseo.** El fichero con el candidato insertado sigue siendo Java válido.
4. **Firma y resto del fichero.** El método conserva su nombre y sus tipos, no desaparece ningún otro método y los métodos nuevos no existían ya y se pueden medir.
5. **Límite de ciclomática** (`REFACTOR_MAX_CYCLO_DELTA_PCT`, desactivado con 0). Descarta los candidatos que la aumentan más de ese porcentaje **antes de puntuar**. No quedan en el log como candidatos: solo se anotan sus técnicas en un evento `filter`, o el método queda como `keep_original` si se descartan todos.
6. **Score.** De los que quedan se elige el mejor, que solo se aplica si `S > 0`.

Que el código compile o supere los tests del proyecto **no** se comprueba en el bucle, sino después, con [`validate_refactors.py`](#9-comprobar-que-los-refactors-compilan-y-pasan-los-tests). `REFACTOR_RUN_TESTS` (`never`/`auto`/`always`, **experimental**) ejecuta y cronometra la suite de pruebas del proyecto antes/después del pase cuando hay build tool y tests; el resto del pipeline solo depende del parseo.

## Uso

### 1. Detección local → CSV por proyecto

```bash
python main.py
```

Escanea cada proyecto de `projects/` (una subcarpeta por proyecto) y genera `data/final_methods_dataset_<proyecto>.csv` con los métodos de `cognitive_complexity > CC_THRESHOLD` y sus métricas.

Para cada proyecto indica cuántos ficheros ha analizado y cuántos han dado error. Los métodos de un fichero con error **faltan en el dataset**: la lista completa, con el motivo, queda en `data/scan_errors.csv`. Si algún proyecto no se puede escanear, el script continúa con los demás y termina con código 1.

### 2. Consolidar los CSV en un dataset agregado

```bash
python data/aggregate_method_data.py
```

Genera `data/aggregated_method_data.csv` a partir de todos los `final_methods_dataset_*.csv`, añadiendo una columna `project` con el origen de cada método.

### 3. Clasificador determinista (técnicas candidatas)

```bash
python metrics_classifier.py
```

Aplica las reglas sobre las métricas del agregado y guarda `analysis/output/aggregated_method_data_metrics_labels.csv` con las recomendaciones en las 5 columnas `refactor_*` (valor `1`/`0`), que es la **única fuente que consume el bucle**. Si el CSV de entrada ya trae etiquetas de referencia, imprime además una comparativa de acierto/recall.

### 4. Bucle de refactorización con LLM

```bash
python refactor_loop.py [--project <proyecto>] [--limit N] [--dry-run] [--run-id <nombre>] [--fresh]
```

Lee el dataset clasificado (`analysis/output/aggregated_method_data_metrics_labels.csv`), crea (o reutiliza) las copias de trabajo en `WORK_DIR` y procesa cada método con `refactor_*` = 1. Cada copia contiene **el mismo código que escaneó `main.py`**: el historial del proyecto y, si tenía cambios sin commitear, un commit adicional con ellos. Cada refactor aceptado es un commit que solo toca el fichero del método. Los métodos se localizan por **signatura** (`nombre + tipos de parámetros`, única dentro de una clase) porque tras editar un archivo las líneas cambian. Cada ejecución, llamada al LLM, candidato (válido o no) y decisión se registra en `data/refactor_log.jsonl` como un evento con su tipo (esquema en [docs/log-schema.md](docs/log-schema.md)).

- **Reanudación:** al repetir el mismo comando se saltan los métodos ya resueltos. Si el log se generó con otra configuración (λ, límite de ciclomática, modelo, temperatura, razonamiento, estrategia, pasos, modo o semilla), el bucle se detiene y dice qué ha cambiado, para no mezclar experimentos. `--force-resume` continúa de todos modos.
- **`--run-id <nombre>`:** ejecución independiente, con su propio log (`data/refactor_log_<nombre>.jsonl`) y sus propias copias de trabajo (`out/<nombre>/`). Es la forma recomendada de lanzar un experimento.
- **`--fresh`:** empieza de cero. Borra el log y vuelve a crear las copias desde `projects/`, así que todas las ejecuciones parten del mismo código. Los refactors anteriores no se pierden: quedan en una rama `previa/<fecha>` de cada copia. Con `--project` solo afecta a esos proyectos.
- **`--limit N`:** procesa como máximo N métodos **con técnica y pendientes**, que son los que llaman al LLM. Los ya resueltos y los que no tienen técnica no cuentan. En `run_parallel.py` el límite es por worker.
- **Si el proyecto cambia después de crear la copia**, el bucle avisa en cada método que ya no coincide y trabaja con la versión de la copia. Para partir del código nuevo: vuelve a generar el dataset y usa `--fresh` o `--run-id`.
- **Restos de una ejecución interrumpida:** al arrancar se deshacen los cambios sin commitear de las copias y se borran sus ficheros no rastreados (los ignorados por git, como `target/`, se conservan). No guardes ahí nada propio sin commitear.
- **`--dry-run`:** llama al LLM y mide los candidatos, pero no deja cambios ni commits. Sus entradas del log llevan `dry_run: true` y no cuentan al reanudar, en los resúmenes ni en el dataset de entrenamiento. Con `--fresh` no borra nada.

- **Modos:** `REFACTOR_MODE` solo cambia cómo se pregunta al LLM. Con `batch`, varios métodos van en una petición y la respuesta es un JSON; el lote se divide según `REFACTOR_BATCH_MAX_METHODS` y `REFACTOR_BATCH_OUTPUT_BUDGET` para que la respuesta no se trunque. Con `stream` hay una petición por método y técnica.
- **Reintentos:** iguales en los dos modos. Cada técnica rechazada (no parsea, cambia la firma, falta en la respuesta…) se repite con su error exacto hasta `REFACTOR_BATCH_RETRIES` veces. Si un lote se queda sin respuesta utilizable, se repite por mitades. En batch, lo que siga fallando tiene un último intento individual (`REFACTOR_STREAM_FALLBACK`). Los métodos que acaban sin candidato (`no_valid_candidate` o `llm_error`) se vuelven a intentar al reanudar.
- **Ejecución paralela:** `run_parallel.py` reparte los proyectos entre N workers, de forma que tengan un número parecido de métodos con técnica, y fusiona después los logs parciales. Un proyecto no se divide entre workers, así que el más grande marca la duración mínima. `--projects a,b` limita la ejecución a esos proyectos. Cada worker tiene su propio log, pero **todos comparten el directorio de copias** (`WORK_DIR`, o `WORK_DIR/<run-id>` con `--run-id`): no se pisan porque cada proyecto lo procesa un solo worker. Las opciones de aislamiento son las mismas que en `refactor_loop.py`:
- **Peticiones simultáneas:** `REFACTOR_LLM_CONCURRENCY=N` hace hasta N peticiones al LLM a la vez dentro de cada proyecto. Las decisiones se toman siempre en el mismo orden, así que el resultado no cambia. El total es N por el número de workers: comprueba el límite de tu proveedor. Si se interrumpe, se pierden las respuestas que aún no se hayan decidido (como mucho 3·N lotes).

```bash
python run_parallel.py -n 4 [--run-id <nombre>] [--fresh] [--dry-run --limit N] [--resume F]
```

- **Coste:** cada petición al LLM deja en el log sus tokens de entrada y de salida. `python -m lib.refactor_log <log>` da los totales (detalles en [docs/log-schema.md](docs/log-schema.md#llm_call-una-petición-al-llm)).
- **Panel de progreso:** con `SHOW_TERMINAL=1` (tanto en `refactor_loop.py` como en `run_parallel.py`) se abre una consola aparte con el progreso en vivo —líneas de log, refactors conservados por worker y últimas líneas—; se cierra sola al terminar el proceso.

### 5. Dataset de entrenamiento desde el log

```bash
python data/build_refactor_dataset.py --log data/refactor_log_lambda_05.jsonl \
    --out data/refactor_training_dataset.csv
```

Combina el dataset original de métodos (con sus métricas) y el log del bucle: cada método conserva sus métricas y marca con **un único `1`** la técnica que el bucle aplicó de verdad (refactor con estado `kept` del log); el resto a 0 y los no refactorizados quedan con todo a 0.

### 6. Resumen de los logs

```bash
python -m lib.refactor_log data/refactor_log_lambda_0.jsonl data/refactor_log_lambda_1.jsonl \
    --labels "λ=0" "λ=1" [--cc-threshold 15] [--format text|csv|latex] [--out F]
```

Una columna por log con los recuentos sin ambigüedad: candidatos válidos (filas y únicos por método–técnica), no válidos, llamadas y tokens del LLM, estado final de cada método, aceptados con CC ≤ umbral y Σ ΔCC / Σ ΔCyclo de los aceptados. Lee también los logs anteriores al esquema v2; las reglas de recuento están en [docs/log-schema.md](docs/log-schema.md#cómo-contar).

### 7. Comparar valores de λ sin llamar al LLM

```bash
python -m lib.lambda_rescoring --log data/refactor_log_lambda_0.jsonl --lambdas 0,0.5,1,2 \
    [--observed 1=data/refactor_log_lambda_1.jsonl] [--format text|csv|latex]
```

Re-puntúa con cada λ los candidatos válidos de un solo log, con la misma regla que el bucle (`lib/scoring.py`), y da por λ los aceptados, ΔCC y ΔCyclo, y los métodos con CC ≤ 15 y la reducción de CC sobre bases fijas: todos los métodos del dataset, los elegibles y los aceptados. Detalles en [docs/lambda-rescoring.md](docs/lambda-rescoring.md).

### 8. Reproducir los experimentos de λ

Una ejecución completa por valor de λ, cada una con su log y sus copias. Con el `.env` de los experimentos (ver `.env.example`):

```bash
# Linux / macOS / Git Bash
REFACTOR_CYCLO_PENALTY=0   python run_parallel.py -n 2 --run-id lambda_0
REFACTOR_CYCLO_PENALTY=0.5 python run_parallel.py -n 2 --run-id lambda_05
REFACTOR_CYCLO_PENALTY=1   python run_parallel.py -n 2 --run-id lambda_1
```

```powershell
# PowerShell
$env:REFACTOR_CYCLO_PENALTY = "0";   python run_parallel.py -n 2 --run-id lambda_0
$env:REFACTOR_CYCLO_PENALTY = "0.5"; python run_parallel.py -n 2 --run-id lambda_05
$env:REFACTOR_CYCLO_PENALTY = "1";   python run_parallel.py -n 2 --run-id lambda_1
```

La variable de entorno tiene prioridad sobre el `.env`. Los resultados quedan en `data/refactor_log_lambda_0.jsonl`, `data/refactor_log_lambda_05.jsonl` y `data/refactor_log_lambda_1.jsonl`, que son los nombres que usan los ejemplos de esta sección, y los refactors en `out/lambda_0/`, `out/lambda_05/` y `out/lambda_1/`. Si una ejecución se corta, el mismo comando la reanuda.

> [!NOTE]
> Los logs `refactor_log_lambda_*.jsonl` publicados se generaron antes de que existiera `--run-id`: se renombraron a mano y las copias se restauraron a mano entre ejecuciones.

Comparar así los λ mezcla el efecto de λ con la variabilidad del LLM. Para aislar el de λ basta una ejecución y la [re-puntuación](#7-comparar-valores-de-λ-sin-llamar-al-llm).

### 9. Comprobar que los refactors compilan y pasan los tests

```bash
python validate_refactors.py --project <proyecto> [--run-id <nombre>] [--sample N] [--tests]
```

Aplica los refactors aceptados sobre el código original, en una copia aparte, y dice cuáles no compilan, cuáles rompen tests y qué métodos ejecutan los tests. Detalles y limitaciones en [docs/functional-validation.md](docs/functional-validation.md).

### 10. Analizar los resultados

```bash
# Por qué no mejora un método: causas por proyecto y por técnica, métricas y ejemplos
python -m lib.failure_analysis data/refactor_log_<run-id>.jsonl [--format text|csv|latex] [--examples 3]

# Ejemplos antes/después para la memoria, en Markdown o en lstlisting de LaTeX
python export_examples.py [--run-id <nombre>] [--project <p>] [--technique extract_method] \
    [--per-group 2] [--max-lines 60] [--format latex] [--out ejemplos.tex]
```

- **`lib.failure_analysis`** da una causa a cada método que acaba sin refactor: sin recomendación (y si se quedó a un criterio de Extract Method), sin candidato válido (no parsea, cambia la firma, respuesta truncada, error de la API…) o se mantiene el original (ningún candidato reduce la CC, o la reduce a costa de la ciclomática). Lee logs v1 y v2.
- **`export_examples.py`** elige por cada técnica los refactors que más reducen la CC, y por separado los problemáticos: no compilan, rompen tests, o bajan la CC pero suben la ciclomática. Los dos primeros casos salen de los informes de `validate_refactors.py`, así que conviene lanzarlo antes.

### 11. Comparar el recomendador con el etiquetado original

```bash
python compare_labelers.py data/reference/original_labels_989.csv [--random-forest] [--format latex]
```

Da precisión, recall y F1 por técnica (y micro/macro) frente a las etiquetas originales. Compara sobre los mismos métodos la primera versión del recomendador, la actual y, con `--random-forest`, un Random Forest. Detalles en [docs/labeler-script.md](docs/labeler-script.md#comparación-con-el-etiquetado-original).

### 12. Repetir una ejecución sobre los mismos métodos

Sirve para medir cuánto cambian los resultados al repetir (estabilidad del LLM) y para comparar modelos.

```bash
# Muestra fija, estratificada por proyecto y técnicas
python sample_methods.py --size 60 [--seed 42] [--project P] --out data/sample.csv

# Una ejecución por repetición o por modelo, cada una con su log y sus copias
python refactor_loop.py --run-id rep_1 --methods-file data/sample.csv
python refactor_loop.py --run-id rep_2 --methods-file data/sample.csv
LLM_MODEL=<otro> python refactor_loop.py --run-id otro_1 --methods-file data/sample.csv

# Informe
python -m lib.run_variability data/refactor_log_rep_1.jsonl data/refactor_log_rep_2.jsonl \
    data/refactor_log_otro_1.jsonl [--labels A B C] [--format text|csv|latex]
```

- **`--methods-file`** (también en `run_parallel.py`) acepta cualquier CSV con las columnas `project`, `file` y `method_start_line`. Si algún método no está en el dataset, la ejecución no empieza: con un dataset regenerado, la muestra podría apuntar a otros métodos.
- **`lib.run_variability`** da los resultados de cada ejecución, con media y desviación típica, y compara cada par de ejecuciones método a método: misma decisión, misma técnica, mismos candidatos válidos y mismo ΔCC. Separa los pares con la misma configuración de los que cambian algo (modelo, proveedor, λ, modo…), según la cabecera de cada log.

### 13. Comparar estrategias: baseline, varios pasos y varias técnicas a la vez

```bash
# El LLM elige cómo refactorizar
REFACTOR_STRATEGY=baseline python refactor_loop.py --run-id baseline
# Varios refactors por método, uno a uno o en una sola petición
REFACTOR_MAX_STEPS=3 python refactor_loop.py --run-id pasos_3
REFACTOR_MAX_STEPS=3 REFACTOR_STRATEGY=combined python refactor_loop.py --run-id combinado_3

python -m lib.strategy_comparison data/refactor_log_<referencia>.jsonl data/refactor_log_baseline.jsonl \
    data/refactor_log_pasos_3.jsonl data/refactor_log_combinado_3.jsonl
```

Con `REFACTOR_STRATEGY=baseline` el LLM decide cómo reducir la CC de los mismos métodos y con el mismo número de candidatos. Con `REFACTOR_MAX_STEPS` > 1 cada método se sigue refactorizando mientras quede código con CC > 15 y mejore. La tabla compara las técnicas usadas, la CC y la ciclomática finales, los métodos con CC ≤ 15 y el coste. Detalles y limitaciones en [docs/refactoring-strategies.md](docs/refactoring-strategies.md).

### 14. Uso directo del analizador AST

```bash
# Escaneo de un proyecto: métodos con cognitive_complexity > umbral (15 por defecto)
# y ficheros que no se han podido analizar: {"files": N, "methods": [...], "errors": [...]}
java -jar ast-analyzer/ast-analyzer.jar scan <raiz_proyecto> [umbral]

# Por línea (usado para localizar el método original del dataset)
java -jar ast-analyzer/ast-analyzer.jar <archivo.java> <linea>

# Por signatura: nombre + tipos de parámetros
java -jar ast-analyzer/ast-analyzer.jar <archivo.java> "nombreMetodo(int, String)"

# Por signatura con clase contenedora (varias clases en el archivo)
java -jar ast-analyzer/ast-analyzer.jar <archivo.java> "MiClase.nombreMetodo(int)"

# Todos los métodos de un archivo (así se mide lo que añade un candidato)
java -jar ast-analyzer/ast-analyzer.jar <archivo.java> --all

# Servidor: una petición JSON por línea y una respuesta por línea, sin arrancar otra JVM
echo '{"file": "A.java", "anchor": "--all"}' | java -jar ast-analyzer/ast-analyzer.jar serve
```

El modo `serve` es el que usan los scripts de Python. Cada petición lleva `anchor` (línea, firma o `--all`) y el código, en `file` (ruta) o en `source` (texto). La respuesta es `{"result": …}` o `{"error": "…"}`.

En las signaturas, los tipos se escriben **como en el código fuente**: el analizador compara el texto, sin resolver los `import`. Si el método declara `String`, `java.lang.String` no lo encuentra, y al revés. Los espacios dan igual.

Las raíces de fuentes se autodetectan por módulo: cada directorio con `pom.xml`, `build.gradle` o `build.xml` aporta su `src/main/java` (o `src` en layouts Ant); se excluyen tests y directorios de build.

## Tests

Suite con `unittest`, ejecutable desde la raíz del repositorio (con el JAR compilado):

```bash
python -m unittest discover -s tests -v
```

Con cobertura (`pip install -r requirements-dev.txt`):

```bash
python -m coverage run -m unittest discover -s tests && python -m coverage report
```

Los tests comprueban **comportamiento observable**, no la implementación, para poder reorganizar el código sin reescribirlos:

| Fichero | Qué fija |
|---|---|
| `test_analyzer.py` | El CLI del analizador: Cognitive Complexity según la especificación de SonarSource, ciclomática, métricas de `docs/ast-metrics.md`, búsqueda por línea/firma y modo `scan` |
| `test_candidates.py` | Qué cuenta como complejidad de un candidato (`lib/candidates.py`): métodos nuevos, repetidos, perdidos o que no se pueden medir |
| `test_refactor_loop.py` | El bucle de principio a fin con un LLM simulado por HTTP, el JAR real y git: qué se aplica, qué se descarta, qué queda en el log, reanudación y modos stream/batch |
| `test_refactor_log.py` | Lectura de logs v1 y v2 y el resumen `python -m lib.refactor_log` (cada candidato se cuenta una vez) |
| `test_lambda_rescoring.py` | Re-puntuación de λ: la regla de selección con otros λ, desempates, bases fijas y comparación con una ejecución |
| `test_llm_client.py` | El protocolo con un endpoint compatible con OpenAI (servidor local): SSE, reintentos, errores y JSON |
| `test_config.py` | `lib/config.py`: rutas y tipos, que el README y `.env.example` estén al día y que el pipeline funcione desde cualquier directorio |
| `test_data_pipeline.py` | `main.py` → agregado → dataset clasificado, y el dataset de entrenamiento |
| `test_classifier.py` | Las reglas de `docs/labeler-script.md` e invariantes (máximo dos técnicas, determinismo) |
| `test_compare_labelers.py` | Precisión, recall y F1 (contrastados con scikit-learn) y comparación de recomendadores |
| `test_results.py` | Causas de los métodos sin refactor y ejemplos antes/después |
| `test_validate_refactors.py` | La validación funcional con un build simulado: qué refactor rompe la compilación o los tests, muestra, cobertura y detección de Maven, Gradle y Ant |
| `test_workspace.py`, `test_tooling.py` | Copias de trabajo, reparto en paralelo, fusión de logs y panel de progreso |

- **Aislamiento:** `tests/__init__.py` fija la configuración y apunta el LLM a un puerto cerrado; la suite no lee el `.env`, no hace llamadas reales y no escribe en `data/`, `projects/` ni `out/`.
- **Fallos conocidos:** los tests marcados con `@known_bug(N)` describen el comportamiento esperado que hoy falla por la issue #N, y cuentan como *expected failure*. Cuando se arregla el fallo, la suite falla con *unexpected success*: quita el decorador para que el test quede como protección.
- **Requisitos:** sin `java`, el JAR o `git`, los tests que los necesitan se omiten; con `TFM_STRICT_TESTS=1` (así se ejecuta en CI) la suite falla en su lugar.
- **CI:** `.github/workflows/tests.yml` compila el analizador y ejecuta la suite en Ubuntu (Python 3.10) y Windows (Python 3.12), con un mínimo de cobertura del 70 % (`.coveragerc`).

## Técnicas de refactorización

Cada método se etiqueta con hasta 2 de las 5 técnicas siguientes (columnas `refactor_*` del dataset clasificado):

| Técnica | Columna en el CSV |
|---|---|
| Extract Method | `refactor_extract_method` |
| Colapsar `if` anidados con `&&` | `refactor_collapse_ifs_with_and` |
| Lambda Map (`stream().map()`) | `refactor_lambda_map` |
| Lambda Filter + Map (`stream().filter().map()`) | `refactor_lambda_filter_map` |
| Lambda Reduce (`stream().reduce()`) | `refactor_lambda_reduce` |

Las reglas exactas del clasificador se documentan en [docs/labeler-script.md](docs/labeler-script.md).

## Estructura del repositorio

```
java-cognitive-refactor/
├── main.py                  # Detección local → CSV por proyecto
├── metrics_classifier.py    # Clasificador determinista (reglas sobre métricas)
├── refactor_loop.py         # Bucle de refactorización con LLM
├── run_parallel.py          # Lanzador paralelo del bucle (N workers)
├── validate_refactors.py    # Validación funcional: compilación, tests y cobertura
├── export_examples.py       # Ejemplos antes/después en Markdown o LaTeX
├── compare_labelers.py      # P, R y F1 de los recomendadores frente al etiquetado original
├── sample_methods.py        # Muestra fija de métodos para repetir ejecuciones
├── lib/
│   ├── config.py · techniques.py                # configuración y técnicas
│   ├── ast_analyzer.py · java_source.py         # analizador y edición de ficheros Java
│   ├── llm_client.py · prompts.py · generation.py  # peticiones al LLM, individuales o en lotes
│   ├── candidates.py · scoring.py · workspace.py   # medir y elegir candidatos, copias en out/
│   ├── run_log.py · refactor_log.py             # escribir y leer el log
│   ├── progress.py · progress_monitor.py        # progreso en consola
│   ├── build_tool.py · coverage.py              # validación funcional
│   ├── dataset.py                               # leer el dataset clasificado o parte de él
│   └── lambda_rescoring.py · failure_analysis.py · label_metrics.py · run_variability.py · strategy_comparison.py   # análisis
├── ast-analyzer/            # Analizador Java (Maven + JavaParser) → .jar
├── data/                    # Scripts de agregación/dataset y salidas (CSV, logs)
├── analysis/                # (no versionado) dataset clasificado (output/) y análisis locales
├── Graficas/                # Figuras de la memoria (PDF y PNG)
├── tests/                   # Tests (unittest) + fixtures Java; CI en .github/workflows/
├── docs/                    # ast-metrics.md · labeler-script.md · log-schema.md · lambda-rescoring.md · refactoring-strategies.md · images/
├── projects/                # (no versionado) proyectos Java a analizar
├── out/                     # (no versionado) copias de trabajo del refactor
├── CHANGELOG.md             # Versiones del sistema y qué cambia entre ellas
├── requirements.txt
├── .env.example             # Plantilla de configuración
└── README.md
```

## Documentación

- [CHANGELOG.md](CHANGELOG.md) — versiones del sistema y qué cambia entre ellas.
- [docs/ast-metrics.md](docs/ast-metrics.md) — métricas estructurales que extrae el analizador por método.
- [docs/labeler-script.md](docs/labeler-script.md) — reglas de activación y priorización del clasificador.
- [docs/log-schema.md](docs/log-schema.md) — eventos del log del bucle, cómo contarlos y diferencias con los logs v1.
- [docs/functional-validation.md](docs/functional-validation.md) — cómo se comprueba que los refactors compilan y conservan el comportamiento, y sus limitaciones.
- [docs/refactoring-strategies.md](docs/refactoring-strategies.md) — qué se pide al LLM en cada estrategia y cómo compararlas.
- [docs/lambda-rescoring.md](docs/lambda-rescoring.md) — comparación de λ sobre un mismo conjunto de candidatos y bases fijas.
