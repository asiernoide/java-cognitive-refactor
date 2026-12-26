# Estrategias de refactorización

`REFACTOR_STRATEGY` decide qué se le pide al LLM. Todo lo demás es igual en todas: los mismos métodos, validación, medida, score, límite de ciclomática y log.

| Valor | Qué se pide por método |
|---|---|
| `recommended` (por defecto) | Un candidato por técnica recomendada |
| `baseline` | El mismo número de candidatos, con un prompt genérico que no nombra ninguna técnica |
| `combined` | Un solo candidato que aplica varias de las técnicas recomendadas, con un máximo de `REFACTOR_MAX_STEPS` transformaciones |

`REFACTOR_MAX_STEPS` (1 por defecto) permite además encadenar varios refactors por método con `recommended` y con `baseline`.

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

## Varios refactors por método

Con un solo refactor, parte de los métodos sigue con CC > 15. Hay dos formas de seguir, con el mismo límite X de transformaciones:

```bash
REFACTOR_MAX_STEPS=3 python refactor_loop.py --run-id pasos_3                                  # una a una
REFACTOR_MAX_STEPS=3 REFACTOR_STRATEGY=combined python refactor_loop.py --run-id combinado_3   # en una petición
```

**Una a una.** Después de cada refactor se vuelve a medir el código del método: él y los métodos que se le han extraído. Si alguno tiene CC > `CC_THRESHOLD`, se sigue con el de más CC para el que el clasificador recomiende alguna técnica con sus métricas nuevas. Se para cuando:

- ninguno pasa del umbral;
- no hay técnica que recomendar;
- el mejor candidato no mejora (S ≤ 0) o no hay ninguno válido;
- se llega a X pasos.

Cada paso se puntúa frente al anterior. El límite de ciclomática (`REFACTOR_MAX_CYCLO_DELTA_PCT`) se aplica al total frente al método original. Todos los pasos de un método van en **un commit y una decisión**, así que `validate_refactors.py` y los recuentos funcionan igual que con uno.

**En una petición.** `combined` pide una versión del método con hasta X transformaciones de las técnicas recomendadas, y el LLM dice cuáles ha usado. Hay un solo candidato por método, sin alternativas entre las que elegir. Nada comprueba que el LLM respete el límite.

> [!IMPORTANT]
> El umbral para seguir se mira **método a método**, como hace SonarQube. En cambio, «Con CC ≤ 15 al final» suma el método principal y los extraídos, como en el resto del proyecto. Un refactor puede dejar una suma de 20 sin que ningún método pase de 15: en ese caso no se sigue. La fila «Sin ningún método con CC > 15 al final» recoge ese criterio.

## La tabla

```bash
python -m lib.strategy_comparison data/refactor_log_<referencia>.jsonl data/refactor_log_<otra>.jsonl [...]
```

La primera columna es la referencia. Se comparan solo los métodos que están en todos los logs. Las llamadas y los tokens son la suma de cada log entero, así que las ejecuciones deben cubrir los mismos métodos; si no, sale un aviso.

Con `baseline` y `combined`, las técnicas se reconocen por palabras clave en la descripción del LLM (`declared_techniques` en `lib/strategy_comparison.py`). Un refactor puede contar en varias filas. «Guard clauses» y «Streams» (sin indicar el patrón) tienen fila propia y el resto va a «Otra». El texto original queda en el log, así que se puede reclasificar sin repetir la ejecución. Conviene revisar una muestra a mano antes de citar esas filas.

## Limitaciones

- En el baseline, el formato de respuesta incluye un campo para métodos nuevos, igual que con las técnicas recomendadas. Eso sugiere al LLM que puede extraer métodos.
- El LLM puede describir mal lo que ha hecho.
- Los logs de `baseline` y `combined` no sirven para `data/build_refactor_dataset.py`: no hay una técnica del dataset que asignar. En los de varios pasos cuenta la técnica del primero, que es la que se eligió con las métricas del dataset.
- La re-puntuación de λ solo usa los candidatos del primer paso: los demás parten de un código que con otro λ podría ser distinto.
