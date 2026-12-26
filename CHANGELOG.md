# Versiones del sistema

Qué cambia en cada versión y qué resultados salen de ella. Los resultados de versiones distintas no se pueden comparar directamente: cambian el conjunto de métodos, las técnicas recomendadas o la forma de generar los candidatos.

Desde la versión sin publicar, cada ejecución guarda en su log el commit y la configuración (evento `run_config`, ver [docs/log-schema.md](docs/log-schema.md)). En los logs anteriores no consta.

## Sin publicar

**Cambian los resultados.** Hay que volver a generar los datasets y repetir las ejecuciones para compararlas con otras.

- **Análisis:** se leen los ficheros con sintaxis de Java 14 a 17, que antes se perdían (#5). Se corrigen las métricas de `if` anidados (#7, #8) y los patrones de bucle map, filter+map y reduce (#9, #10), de los que dependen las recomendaciones.
- **Firmas:** `method_signature` incluye los puntos de los varargs, `m(String...)` (#19).
- **CC de los candidatos:** se suma la de los métodos auxiliares de cualquier técnica, no solo de Extract Method (#1).
- **Generación:** cada técnica que falla se reintenta con su error, en batch y en stream (#13, #47), y las respuestas truncadas se descartan (#12).
- **Desempates:** dependen solo de la semilla y del método, no del orden ni de los workers (#41).

**No cambian los resultados**

- Log con esquema fijo y cabecera por ejecución (#15), carpeta propia por ejecución (#3, #4) y configuración en `lib/config.py` (#18).
- Varias peticiones simultáneas al LLM por proyecto con `REFACTOR_LLM_CONCURRENCY` (#46).
- El analizador es un único proceso durante toda la ejecución, y los candidatos se miden en memoria (#45).
- Los errores de escaneo se informan en lugar de perderse (#17).
- Los ficheros Java conservan su codificación y sus saltos de línea.
- Herramientas nuevas: re-puntuación de λ (#25), validación funcional (#24), análisis de casos sin éxito (#30), ejemplos (#31), comparación de recomendadores (#26), repetición sobre una muestra fija (#28), baseline sin técnicas recomendadas (#27) y varios refactors por método (#29).

## v3-lambda-runs (propuesta)

Septiembre de 2026, desde `ee75781`. Comparación de λ = 0, 0,5 y 1 sobre 1046 métodos de 5 proyectos.

- Modo batch con reintentos y ejecución en paralelo.
- Desempate del clasificador por la métrica de activación (`9f0abd0`).
- `simple_foreach_count` corregida y tests de Ant fuera del escaneo (`b1cf183`). Las etiquetas no cambian.
- DeepSeek V4.1 Flash por defecto (`ebae5f1`).

**Resultados:** logs `refactor_log_lambda_*.jsonl` y figuras de `Graficas/`.

## v2-local-analyzer (propuesta)

Agosto y septiembre de 2026, desde `19a2de6`. Sin SonarQube.

- Detección y complejidad cognitiva en el analizador local: 1046 métodos.
- Recomendador por reglas sobre métricas (`metrics_classifier.py`).
- Bucle de refactorización con LLM (`27f687f`) y modo batch (`7d7453b`), con DeepSeek V4 Flash.

**Resultados:** ejecuciones con DeepSeek V4. No son comparables con las de v3, porque el bucle cambió entre unas y otras.

## v1-sonarqube (propuesta)

Junio de 2026, de `5c29fc4` a `b963f4a`.

- Detección con la API de SonarQube: 989 métodos, con un máximo de 500 por proyecto.
- Técnicas asignadas por un etiquetador que leía el código fuente. El script no se conserva; sus etiquetas, sí.
- Random Forest entrenado con esas etiquetas.

**Resultados:** tabla de F1 del Random Forest.
