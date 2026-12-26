# Estrategias de refactorización

`REFACTOR_STRATEGY` decide qué se le pide al LLM. Todo lo demás es igual en todas: los mismos métodos, validación, medida, score, límite de ciclomática y log.

| Valor | Qué se pide por método |
|---|---|
| `recommended` (por defecto) | Un candidato por técnica recomendada, con la descripción de la técnica |
| `baseline` | El mismo número de candidatos, con un prompt genérico que no nombra ninguna técnica |

## Baseline

Mide cuánto aporta el recomendador: qué parte de la reducción de CC consigue el LLM sin ninguna indicación.

```bash
python sample_methods.py --size 100 --out data/sample.csv     # opcional: una parte de los métodos
python refactor_loop.py --run-id recomendado --methods-file data/sample.csv
REFACTOR_STRATEGY=baseline python refactor_loop.py --run-id baseline --methods-file data/sample.csv

python -m lib.strategy_comparison data/refactor_log_recomendado.jsonl data/refactor_log_baseline.jsonl \
    [--labels Recomendado Baseline] [--format text|csv|latex]
```

- **Mismos métodos.** También en el baseline, solo llegan al LLM los que tienen alguna técnica recomendada.
- **Mismo número de candidatos.** Un método con dos técnicas recomendadas recibe dos alternativas (`alternative_1` y `alternative_2` en el log). En batch se piden en la misma petición y el prompt pide que sean distintas. En stream son peticiones iguales e independientes, así que pueden coincidir: la fila «Candidatos distintos por método» cuenta las alternativas, no si su código es distinto.
- **Técnica usada.** El LLM la describe con sus palabras después de refactorizar (`declared_technique`). No se le da una lista para elegir, porque la lista ya sería una recomendación.

### La tabla

La primera columna es la referencia. Se comparan solo los métodos que están en todos los logs. Las llamadas y los tokens son la suma de cada log entero, así que las ejecuciones deben cubrir los mismos métodos; si no, sale un aviso.

Las técnicas del baseline se reconocen por palabras clave en la descripción del LLM (`declared_techniques` en `lib/strategy_comparison.py`). Un refactor puede contar en varias filas. «Guard clauses» y «Streams» (sin indicar el patrón) tienen fila propia y el resto va a «Otra». El texto original queda en el log, así que se puede reclasificar sin repetir la ejecución. Conviene revisar una muestra a mano antes de citar esas filas.

### Limitaciones

- El formato de respuesta incluye un campo para métodos nuevos, igual que con las técnicas recomendadas. Eso sugiere al LLM que puede extraer métodos.
- El LLM puede describir mal lo que ha hecho.
- Un log del baseline no sirve para `data/build_refactor_dataset.py`: no hay una técnica del dataset que asignar.
