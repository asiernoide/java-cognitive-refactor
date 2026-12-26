# AST Analyzer — Métricas extraídas

Métricas estructurales calculadas por `ast-analyzer.jar` para cada método Java analizado. El analizador localiza el método en el AST —por línea, por signatura o mediante el modo `scan` de un proyecto— y devuelve el siguiente conjunto de métricas en formato JSON.

Además, calcula la `cognitive_complexity` replicando el algoritmo de Cognitive Complexity de SonarSource (ver [README — Complejidad cognitiva local](../README.md#complejidad-cognitiva-local)).

## Sintaxis admitida

El analizador lee código hasta **Java 17**. Si un fichero no se puede leer con ese nivel, lo reintenta con Java 16 y Java 11, porque JavaParser prohíbe usar como identificador `sealed`, `permits` y `record`, que en Java son nombres válidos y aparecen en proyectos reales.

Una **switch expression** (`x = switch (k) { case 1 -> …; }`) se trata así:

- sus `case` cuentan en `switch_case_count`, `branch_count` y `cyclomatic_complexity`, igual que los de una sentencia `switch`. Cuenta cada palabra `case`, no cada constante: `case 1, 2 ->` suma 1;
- **no suma `cognitive_complexity`** ni aumenta el anidamiento de lo que contiene. Es lo que hace la regla `java:S3776`: el `CognitiveComplexityVisitor` de sonar-java solo trata la sentencia `switch` (comprobado de la versión 6.15 a la 9.0).

## Alcance del escaneo (`scan`)

Para replicar la regla `java:S3776` de SonarQube, el modo `scan` **no incluye**:

- métodos declarados dentro de **clases anónimas o locales**, incluidos los `record` locales (su complejidad sí se contabiliza dentro del método contenedor);
- métodos `equals` y `hashCode` ([SONARJAVA-4335](https://github.com/SonarSource/sonar-java/commit/85a99860ef908cb028fbbce48b3c31fe6acd41db)).

De este modo, el conjunto de métodos detectados coincide con el que SonarQube reportaría como issues.

La salida es un objeto JSON con tres campos: `methods` (los métodos por encima del umbral, con su `file` y las métricas de este documento), `files` (número de archivos leídos) y `errors` (`file` y `message` de los que no se han podido analizar, cuyos métodos faltan en `methods`).

---

## Identificación del método

| Métrica | Tipo | Descripción |
|---|---|---|
| `method_name` | string | Nombre del método analizado. |
| `method_start_line` | int | Línea de inicio del método en el archivo fuente. |
| `method_end_line` | int | Línea de fin del método en el archivo fuente. |
| `file` | string | Solo en el modo `scan`: ruta del fichero relativa a la raíz del proyecto, con `/`. |
| `method_signature` | string | Signatura `nombre(tipo1,tipo2)`, única dentro de una clase. Los tipos se escriben como en el código fuente (`String` y `java.lang.String` no coinciden) y los varargs, con sus puntos (`String...`). Sirve para localizar el método por signatura (`java -jar ast-analyzer.jar <archivo> "nombre(tipos)"`), necesaria tras un refactor porque las líneas cambian. |
| `enclosing_class` | string | Clase(s) contenedora(s) separadas por `.` (p.ej. `Outer.Inner`). Permite desambiguar firmas repetidas en distintas clases del mismo archivo (`java -jar ast-analyzer.jar <archivo> "Clase.nombre(tipos)"`). Basta con los últimos niveles (`Inner` para `Outer.Inner`), pero con el nombre completo de cada clase. |

---

## Tamaño

| Métrica | Tipo | Descripción |
|---|---|---|
| `loc` | int | Líneas de código del método (`end_line - start_line + 1`), calculadas sobre el rango exacto del método según el AST. |
| `statement_count` | int | Número de statements con valor semántico real (asignaciones, llamadas, returns, bucles, condicionales). Se excluyen bloques vacíos y puntos y coma sueltos. Señal principal para detectar candidatos a **Extract Method**. |
| `parameter_count` | int | Número de parámetros del método. Métodos con 5+ parámetros suelen indicar sobrecarga de responsabilidades y son candidatos a **Extract Method** o a encapsular parámetros en un objeto. |
| `return_count` | int | Número de sentencias `return` en el método. Múltiples puntos de salida temprana indican validaciones o ramas independientes extraíbles a métodos separados (**Extract Method**). |

---

## Complejidad estructural

| Métrica | Tipo | Descripción |
|---|---|---|
| `cognitive_complexity` | int | Complejidad cognitiva, como la regla `java:S3776` de SonarQube (ver [README](../README.md#complejidad-cognitiva-local)). |
| `branch_count` | int | Número total de ramas en el método: cada `if`, cada `else`, cada `case` de un `switch` (sentencia o expresión) y cada `catch`. Indica la complejidad de flujo independientemente de su profundidad. |
| `max_if_nesting` | int | Máxima profundidad alcanzada por `if` anidados dentro de otros `if`. Cuenta los `if` de cualquier bloque del método, también dentro de `case`, `catch`, `synchronized`, lambdas y clases anónimas. Un `else-if` en cadena plana no incrementa la profundidad. Valor 3 o superior suele indicar código difícil de seguir. |
| `try_catch_count` | int | Número de bloques `try/catch` en el método. Cada bloque es una sección autocontenida candidata natural a **Extract Method**. Dos o más bloques `try/catch` son un indicador muy fuerte. |
| `cyclomatic_complexity` | int | Complejidad ciclomática de McCabe: `1 + puntos de decisión`. Puntos de decisión: `if`, `while`, `do`, `for`, `foreach`, `case` (sin `default`), `catch`, ternario (`?:`) y cada operador `&&` o `\|\|` (cada operador cuenta 1, sin colapsar cadenas). Complementa a la CC: permite medir si un refactor reduce la complejidad cognitiva a costa de otras métricas. |
| `method_invocations` | int | Número de llamadas a métodos dentro del método (proxy de trabajo/allocaciones). Útil para comparar antes/después de un refactor. |
| `switch_case_count` | int | Número total de etiquetas `case` en todos los `switch` del método, sean sentencias o expresiones. Un `switch` con 5+ casos sugiere **Extract Method** (cada caso a su propio método) o **Replace Conditional with Polymorphism**. |

---

## Patrón: colapsar ifs con `&&`

| Métrica | Tipo | Descripción |
|---|---|---|
| `nested_if_chains` | int | Número de cadenas de `if` anidados **directamente**, sin statements entre medias y **sin `else`** en ninguno de los dos `if`. Detecta el patrón `if(a){ if(b){...` que puede simplificarse en `if(a && b){...` sin alterar la semántica. No cuenta si el `if` interior tiene `else`, si lo tiene el exterior (con `a` cierta y `b` falsa, el código colapsado ejecutaría el `else` y el original no) ni si hay código entre los `if`. |
| `nested_if_chains_with_else` | int | Número de cadenas de `if` anidados directamente donde el `if` interior **sí tiene `else`**. Estos no son colapsables con `&&` porque el `else` pertenece al `if` interior y cambiaría el comportamiento. Son candidatos a **Extract Method** en su lugar. |

---

## Patrones: uso de streams y lambdas

| Métrica | Tipo | Descripción |
|---|---|---|
| `foreach_count` | int | Número total de bucles `for-each` en el método. Un número elevado sugiere que el método podría beneficiarse de la API de streams de Java. |
| `simple_foreach_count` | int | Número de bucles `for-each` cuyo cuerpo no contiene ninguna estructura de control anidada (`if`, bucles, `try/catch`, `switch`). Estos son los más directamente convertibles a una operación de stream (`map`, `forEach`, `collect`). |
| `map_candidate_loops` | int | Foreach cuyo cuerpo es **una única sentencia simple que no acumula**. Transformación directa de cada elemento, candidato a `stream().map().collect()`. Ejemplo: `for (User u : users) { result.add(u.getName()); }` |
| `filter_map_candidate_loops` | int | Foreach cuyo cuerpo es **un único `if` sin `else`** con una única sentencia simple dentro que no acumula. Combina filtrado y transformación, candidato a `stream().filter().map().collect()`. Ejemplo: `for (User u : users) { if (u.isActive()) result.add(u.getName()); }` |
| `reduce_candidate_loops` | int | Foreach que **acumula en una variable declarada fuera del bucle**, con una o dos sentencias simples en total y, como mucho, un `if` de guarda sin `else`. Candidato a `stream().filter().reduce()` o `stream().collect()`. Ejemplo: `for (int n : numbers) { if (n > 0) total += n; }` |
| `loop_body_max_statements` | int | Máximo número de statements dentro del cuerpo de un mismo bucle (`for`, `foreach`, `while`, `do-while`). Valores bajos (1-2) indican bucles trivialmente convertibles a stream; valores altos (5+) indican bucles que requerirían una reescritura mayor y que probablemente deban extraerse a un método propio. |

### Cómo se reparten los foreach entre los tres patrones

Cada `for-each` cuenta como mucho en uno de los tres patrones (`map`, `filter_map` o `reduce`):

- **Sentencia simple:** una expresión o la declaración de una variable local, sin estructuras de control dentro. Si en el cuerpo hay un bucle, `try`, `switch`, `return`, `throw`, `break` o `continue`, el bucle no es candidato a ninguno. Los `;` sueltos no cuentan.
- **Acumulación:** `x += e` (o cualquier asignación compuesta), `x++`, `x = … x …` (p. ej. `max = Math.max(max, e)`) y el máximo o mínimo con guarda, `if (e > max) max = e`. `x` tiene que ser una variable o un campo propio declarado fuera del bucle. `lista.add(e)` no es una acumulación: es el resultado de un `map` o un `filter`.
- **La acumulación decide.** `total += n` cuenta en `reduce` aunque sea la única sentencia del cuerpo.
- **Un índice no es una acumulación.** En `a[i] = x; i++;`, `i` lo usa otra sentencia del cuerpo, así que el bucle no cuenta.

| Bucle | `map` | `filter_map` | `reduce` |
|---|:-:|:-:|:-:|
| `for (String s : in) out.add(s.trim());` | 1 | 0 | 0 |
| `for (String s : in) { if (s != null) out.add(s); }` | 0 | 1 | 0 |
| `for (int n : xs) { if (n > 0) total += n; }` | 0 | 0 | 1 |
| `for (X x : xs) { sum += x.a; count++; }` | 0 | 0 | 1 |
| `for (int n : xs) { if (n > 0) foo(); bar(); }` | 0 | 0 | 0 |
| `for (int n : xs) { if (n > 0) return n; }` | 0 | 0 | 0 |

---

## Relación con las técnicas de refactorización

El clasificador (`metrics_classifier.py`) solo usa estas métricas para recomendar técnicas. Las reglas y los umbrales están en [labeler-script.md](labeler-script.md).

| Técnica | Métricas que usa |
|---|---|
| Extract Method | `loc`, `statement_count`, `branch_count`, `nested_if_chains_with_else`, `max_if_nesting`, `foreach_count` |
| Colapsar `if` con `&&` | `nested_if_chains` |
| Lambda Map | `map_candidate_loops` |
| Lambda Filter + Map | `filter_map_candidate_loops` |
| Lambda Reduce | `reduce_candidate_loops` |

`cognitive_complexity` decide qué métodos entran en el dataset. Con ella y `cyclomatic_complexity` se puntúan los refactors. Las demás (`parameter_count`, `return_count`, `try_catch_count`, `switch_case_count`, `method_invocations`, `simple_foreach_count`, `loop_body_max_statements`) son informativas.
