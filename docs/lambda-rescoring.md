# Re-puntuación de λ sobre un mismo conjunto de candidatos

`python -m lib.lambda_rescoring` compara varios valores de λ **sin llamar al LLM**. Toma los candidatos válidos de un solo log y vuelve a aplicar con cada λ la regla de selección del bucle. Así, las diferencias entre λ solo se deben a λ.

## Por qué

Con un log por λ, cada comparación mezcla el efecto de λ con lo que cambie entre ejecuciones: salidas distintas del LLM, errores de API o métodos que se vuelven a procesar. El log ya guarda la CC y la ciclomática de cada candidato válido, que es todo lo que necesita la regla de selección.

## Regla

La misma del bucle, en `lib/scoring.py`:

- S = ΔCC − λ·max(0, ΔCyclo), con ΔCC = CC_base − CC_candidato y ΔCyclo = Cyclo_candidato − Cyclo_base.
- Gana el candidato de mayor S. En empate, el de menor ciclomática y, si persiste, uno al azar.
- El ganador se acepta solo si S > 0.

Diferencias con el bucle:

- El azar depende solo de la semilla (`--seed`, 42 por defecto) y del método, igual que en el bucle: el resultado es reproducible y no cambia con el orden ni con el reparto entre workers.
- Si una pareja (método, técnica) tiene varios candidatos en el log porque el método se reprocesó, vale el último.
- En los logs con varios refactors por método (`REFACTOR_MAX_STEPS` > 1), solo usa los candidatos del primer paso.
- No aplica el límite opcional de ciclomática (`REFACTOR_MAX_CYCLO_DELTA_PCT`), desactivado en las ejecuciones de λ.

## Bases fijas

Las métricas se dan sobre tres bases. Las dos primeras salen del dataset clasificado (`--dataset`) y no dependen de λ:

| Base | Qué métodos | Con el dataset actual |
|---|---|---|
| Todos | Todos los métodos del dataset (los que superan el umbral de detección) | 1046 |
| Elegibles | Los que tienen alguna técnica recomendada (`refactor_*` = 1) | 764 |
| Aceptados | Los que se refactorizan con ese λ | Cambia con λ |

Un método no aceptado conserva su CC original; uno aceptado pasa a la CC del candidato aplicado. Por base se dan los métodos que quedan con CC ≤ umbral (`--cc-threshold`, 15 por defecto: los que dejan de incumplir la regla S3776 de SonarQube) y la reducción de la CC total.

**Las bases son 1046 y 764.** El log y el dataset tienen que venir del mismo análisis, porque los métodos se identifican por proyecto, fichero y línea de inicio. Los logs de λ actuales se generaron con el dataset de 1046 métodos y las recomendaciones de `metrics_classifier.py` (764 elegibles). Los recuentos 989 y 678 pertenecen al análisis anterior (otro analizador y otro etiquetador) y no tienen candidatos con los que re-puntuar.

En el log, la CC base de cada candidato es la que midió el bucle sobre la copia de trabajo. Coincide con la del dataset salvo en `doSaveJarDecompiled` de bytecode-viewer (31 en el dataset y 29 en el log), porque el proyecto tenía cambios sin commitear que entonces no llegaban a la copia. ΔCC se calcula con la del log, que es con la que se puntuó; la CC total «antes» usa la del dataset.

## Empates

Cuando dos técnicas dan exactamente el mismo S y la misma ciclomática, el bucle elige al azar. La fila «Aceptados con empate exacto» los cuenta. El número de aceptados, ΔCC y las bases no dependen del desempate, pero **el reparto de aceptados por técnica sí**. Para ver cuánto varía, repite con otras `--seed`.

## Comparar con una ejecución

`--observed λ=LOG` compara, método a método y sobre los elegibles, la decisión re-puntuada con la de una ejecución hecha con ese λ:

- **mismo resultado**: los dos aceptan o los dos rechazan;
- **misma decisión**: además, la misma técnica o una empatada con la elegida.

Re-puntuar un log con su propio λ debe dar el 100 % (comprobación de la regla). Contra una ejecución independiente del LLM, la diferencia mide su variabilidad.

## Uso

```bash
python -m lib.lambda_rescoring --log data/refactor_log_lambda_0.jsonl --lambdas 0,0.5,1,2 \
    --observed 0.5=data/refactor_log_lambda_05.jsonl 1=data/refactor_log_lambda_1.jsonl \
    [--dataset analysis/output/aggregated_method_data_metrics_labels.csv] [--seed 42] \
    [--cc-threshold 15] [--format text|csv|latex] [--out F]
```

Da una columna por λ. Con `--format latex` se obtiene la tabla con `booktabs` y coma decimal.
