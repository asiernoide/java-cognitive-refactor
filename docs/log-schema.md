# Esquema del log del bucle de refactorización

`refactor_loop.py` escribe un fichero JSON Lines (`data/refactor_log.jsonl`, `data/refactor_log_<run-id>.jsonl` con `--run-id`, o el de `--log`): una línea por **evento**. El log sirve para tres cosas: reanudar una ejecución, construir el dataset de entrenamiento (`data/build_refactor_dataset.py`) y calcular las cifras de la evaluación.

Desde el esquema **v2** cada entrada declara qué es (`event`) y con qué versión se escribió (`schema_version`), de modo que un candidato y una decisión no se pueden confundir al contar.

## Campos comunes

| Campo | Tipo | Significado |
|---|---|---|
| `event` | str | `run_config`, `llm_call`, `candidate`, `filter`, `decision` o `tests` |
| `schema_version` | int | `2` (los logs v1 no lo tienen) |
| `timestamp` | str | `AAAA-MM-DDTHH:MM:SS`, hora local |
| `project`, `file`, `start_line` | str, str, int | Identidad del método: proyecto, fichero relativo y línea de inicio **en el proyecto original** (no cambia aunque el método se edite) |
| `signature` | str | Firma del método (`nombre(tipos)`) |
| `dry_run` | bool | `true` en todas las entradas de un `--dry-run`; no aparece en las demás |

## Eventos

### `run_config`: cabecera de cada ejecución

Primera línea que escribe cada ejecución (también cada worker de `run_parallel.py`). Guarda lo necesario para saber cómo se generó el log:

`run_id`, `cyclo_penalty` (λ), `max_cyclo_delta_pct`, `cc_threshold`, `seed`, `strategy` (`recommended`/`baseline`/`combined`), `max_steps`, `mode` (`stream`/`batch`), `model`, `base_url`, `temperature`, `reasoning_effort`, `max_tokens`, `llm_concurrency` (peticiones simultáneas), `retries` (reintentos de cada técnica), `batch_max_tokens`, `batch_max_methods` y `stream_fallback` (solo en batch), `projects`, `methods_file` (nombre de la lista de métodos), `limit`, `dry_run`, `git_commit` y `git_dirty` (commit del bucle y si tenía cambios sin commitear).

Al reanudar, el bucle compara su configuración con la última cabecera del log. Si cambia λ, `max_cyclo_delta_pct`, la semilla, la estrategia, los pasos, el modo, el modelo, la temperatura o `reasoning_effort`, se detiene (salvo con `--force-resume`). Si solo cambia el commit, avisa. Las cabeceras de un `--dry-run` no cuentan.

### `llm_call`: una petición al LLM

| Campo | Significado |
|---|---|
| `mode` | `stream` (una técnica de un método) o `batch` (un lote de métodos) |
| `ok` | `true` si hubo respuesta; `false` con `reason` si la llamada falló |
| `prompt_tokens`, `completion_tokens`, `tokens` | Tokens de entrada, de salida y totales que informa el proveedor. `null` si no los informa o si la llamada falló antes de tener respuesta. Una respuesta inservible (p. ej. sin JSON válido) lleva `ok: false` y sus tokens |
| `retry` | `true` si es un reintento con el error del intento anterior |
| `technique` | Solo en `stream` |
| `methods`, `start_lines` | Solo en `batch`: nº de métodos del lote y sus líneas |

Cada petición deja una entrada: la inicial de un lote, sus reintentos y las individuales. Por eso el coste de una ejecución se calcula sumando los `llm_call`, y **solo** los `llm_call`:

```bash
python -m lib.refactor_log data/refactor_log.jsonl    # filas «Tokens…»: total, entrada y salida
```

```python
from lib import refactor_log
llamadas = [e for e in refactor_log.read_log("data/refactor_log.jsonl")
            if refactor_log.event_of(e) == "llm_call"]
coste = sum((e["prompt_tokens"] or 0) * PRECIO_ENTRADA + (e["completion_tokens"] or 0) * PRECIO_SALIDA
            for e in llamadas)
```

Si la fila «Llamadas correctas sin datos de tokens» no es 0, el proveedor no informó del uso de esas llamadas y el total se queda corto.

### `candidate`: un candidato para una pareja método–técnica

Un candidato es una propuesta del LLM para un método con una técnica. `origin` dice qué petición lo generó: la primera (`stream` o `batch`), un reintento con el error (`stream_retry` o `batch_retry`) o el último intento individual tras un lote (`stream_fallback`).

Un candidato puede ser:

- **válido** (`valid: true`): se aplicó sobre la copia, el método sigue parseando con la misma firma y se midió. Lleva `technique`, `base_cc`, `base_cyclo`, `candidate_cc`, `candidate_cyclo`, `candidate_loc`, `candidate_invocations`, `main_cc`/`extracted_cc` y `main_cyclo`/`extracted_cyclo` (la complejidad del candidato es la suma del método principal y de los métodos nuevos que añade, con cualquier técnica), `new_method_count` (cuántos añade), `score` (S = ΔCC − λ·max(0, ΔCyclo)) y `kept`. Si la petición fue individual lleva también sus `tokens`; en un lote no se pueden repartir entre candidatos, así que el campo no aparece.
- **no válido** (`valid: false`): no se pudo medir. Lleva `technique` y `reason`: salida vacía, técnica no permitida, técnica pedida en un lote que no viene en la respuesta, no parsea (con el error del parser), cambia la firma, elimina otros métodos del fichero, añade un método que ya existía o que no se puede medir, o no se pudo insertar en el fichero.

`kept` es `true` **solo** en el candidato que se aplicó al método; si el método se queda como estaba, ningún candidato lo tiene.

Con `REFACTOR_STRATEGY=baseline`, `technique` es `alternative_1`, `alternative_2`…; con `combined`, es `combined`. En los dos casos `declared_technique` es la descripción que da el LLM de lo que ha hecho. La decisión lleva además `recommended`: las técnicas que recomendaba el clasificador.

Con `REFACTOR_MAX_STEPS` > 1, los eventos `llm_call`, `candidate` y `filter` de los pasos siguientes al primero llevan `step` (2, 3…). Los de un método concreto llevan además `target`: la firma del método que se refactoriza en ese paso, que puede ser uno extraído antes. En ellos `base_cc`, `base_cyclo` y `candidate_*` se refieren a `target`; `signature` y `start_line` siguen siendo los del método del dataset.

### `filter`: candidatos descartados por el límite de ciclomática

Solo con `REFACTOR_MAX_CYCLO_DELTA_PCT` > 0, cuando el límite descarta parte de los candidatos de un método: `discarded` (técnicas descartadas), `base_cc`, `base_cyclo`, `reason`. Si los descarta todos, se registra directamente la decisión `keep_original`.

### `decision`: resultado de un método

Una por método y pase. `status` es el resultado y es lo único que lee la reanudación:

| `status` | Significado | ¿Se reintenta al reanudar? |
|---|---|---|
| `kept` | Se aplicó el mejor candidato (S > 0) | No |
| `keep_original` | Ningún candidato mejora lo bastante (S ≤ 0) o todos superan el límite de ciclomática | No |
| `kept_dry_run` | Se habría aplicado, pero era un `--dry-run` | Sí |
| `no_technique` | El método no tiene técnica recomendada | No |
| `no_file` | El fichero no existe en la copia de trabajo | No |
| `no_valid_candidate` | El LLM respondió, pero ninguna técnica dio un candidato válido tras los reintentos | Sí |
| `apply_failed` | El mejor candidato no se pudo volver a aplicar | Sí |
| `llm_error` | El LLM no dio ninguna respuesta utilizable para el método (error HTTP, respuesta truncada o sin el JSON pedido) | Sí |
| `not_found` | El método no se localiza en el original o en la copia | Sí |

Con `kept`, la decisión resume el candidato aplicado con campos propios, **no** con los `candidate_*` del candidato: `technique`, `decision` (`kept+commit` o `kept(dry-run)`), `base_cc`, `base_cyclo`, `chosen_cc`, `chosen_cyclo`, `chosen_loc`, `chosen_invocations`, `chosen_max_cc` (la CC del método con más CC entre el principal y los nuevos) y `score`. Con varios pasos hay **una sola decisión**, con el resultado de todos: `steps` es cuántos se aplicaron, `techniques` sus técnicas en orden y `technique` la del primero. Con `keep_original` y `apply_failed` lleva `best_technique` y `score` del mejor candidato. Las decisiones no llevan `valid`.

Al reanudar, un método puede tener varias decisiones (p. ej. `llm_error` y después `kept`): vale la **última**.

Las decisiones con `dry_run: true` nunca cuentan al reanudar, sea cual sea su `status`.

### `tests`: suite del proyecto antes y después

Con `REFACTOR_RUN_TESTS`: `baseline_seconds`, `baseline_success`, `after_seconds`, `after_success`.

## Cómo contar

`python -m lib.refactor_log LOG [LOG ...]` resume uno o varios logs con estas reglas (salida en texto, CSV o tabla LaTeX con `--format`):

- **Candidatos válidos**: eventos `candidate` con `valid: true`. Se dan también los **únicos** por pareja (método, técnica), porque un método reprocesado deja más de una fila por pareja.
- **Dry-run**: si el log tiene ejecuciones reales, las entradas con `dry_run: true` se ignoran. Un log que solo contiene dry-run se resume entero.
- **Métodos y estados**: la última `decision` de cada método.
- **Aceptados con CC ≤ umbral, Σ ΔCC, Σ ΔCyclo**: sobre las decisiones finales `kept`, con `chosen_cc`/`chosen_cyclo`.
- Con varios logs, cuenta además cuántos candidatos válidos de cada uno son **idénticos** a los del primero (misma pareja, mismas métricas y mismo `timestamp`): un log que comparte candidatos con otro no viene de una ejecución independiente del LLM.

```bash
python -m lib.refactor_log data/refactor_log_lambda_0.jsonl data/refactor_log_lambda_05.jsonl \
    data/refactor_log_lambda_1.jsonl --labels "λ=0" "λ=0,5" "λ=1" --format latex
```

## Logs v1 (anteriores a `schema_version`)

`lib/refactor_log.py` lee también los logs v1 y clasifica cada entrada por sus campos:

| Entrada v1 | Se lee como |
|---|---|
| `event: "llm_batch"` (llamada inicial de un lote, con `tokens`) | `llm_call` correcta |
| `event: "batch"` (error de una llamada de lote) | `llm_call` fallida |
| `event: "tests"` | `tests` |
| Con `status` | `decision` (en `kept`, `candidate_*` hace de `chosen_*`) |
| Con `candidate_cc` o `valid` y sin `status` | `candidate` |
| Resto (aviso del límite de ciclomática) | `filter` |

Diferencias que afectan a los recuentos de un log v1:

- `extracted_cc` y `extracted_cyclo` solo se medían en Extract Method, y un método extraído que no se podía medir contaba como 0. Con las demás técnicas, un candidato que añadía métodos podía parecer mejor de lo que era.
- La decisión `kept` repite `technique` y `candidate_cc` del candidato elegido: **contar las líneas con `candidate_cc` suma candidatos válidos y decisiones `kept`**.
- `kept: true` marca el mejor candidato por score aunque no se aplique (también cuando el método queda `keep_original`).
- Un `--dry-run` se registraba con `status: "kept"` y `decision: "kept(dry-run)"`. Al leer el log se reconoce por `decision` y se ignora.
- Los candidatos no válidos no llevan `start_line`, y en modo stream un error del LLM se registra como candidato no válido.
- Solo se registran las llamadas iniciales de cada lote, no los reintentos ni las llamadas del modo stream, así que los tokens se quedan cortos. Además, en batch cada candidato repite en `tokens` el total de su lote: **no se pueden sumar**.
- En batch, si a un método le fallaba solo una de sus técnicas, esa técnica no se reintentaba. En stream no se reintentaba ninguna.
- En batch, un método sin candidatos quedaba siempre como `llm_error`, aunque el LLM hubiera respondido. En stream, siempre como `no_valid_candidate`.
- En batch, los métodos `not_found` y `no_file` se registran con `valid: true`.
