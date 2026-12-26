# Validación funcional de los refactors

El bucle acepta un refactor si parsea, conserva la firma y mejora las métricas. **No comprueba que compile ni que se comporte igual.** Eso lo hace después `validate_refactors.py`, sobre los commits `refactor:` de una copia de trabajo.

## Uso

```bash
# ¿Compilan todos los refactors aceptados?
python validate_refactors.py --project <proyecto> [--run-id <nombre>]

# Además, ¿pasan los tests y ejecutan los métodos refactorizados?
python validate_refactors.py --project <proyecto> --tests

# Solo una muestra de 50 refactors, siempre la misma con la misma semilla
python validate_refactors.py --project <proyecto> --sample 50 --seed 42
```

Hace falta el JDK con el que compila el proyecto (variable `JAVA_HOME`) y sus dependencias. Reconoce Maven, Gradle y Ant en la raíz del proyecto y usa su wrapper (`mvnw`, `gradlew`) si lo tiene. Si la compilación necesita otras opciones, se indica el comando:

```bash
python validate_refactors.py --project knowage-core --compile-cmd "mvn -q -o -DskipTests -P open-source compile"
```

## Cómo funciona

1. Parte del **código original** en un clon aparte (`out/_validacion/`). Ni la copia de trabajo ni `projects/` se tocan.
2. Compila el original. Si no compila, no se puede validar nada y termina con el error.
3. Aplica los refactors en grupos y compila. Si un grupo falla, lo parte por la mitad hasta encontrar los culpables. Cada culpable **se retira** antes de seguir, para que no se le achaquen sus errores a los siguientes. Un proyecto entero necesita así pocas compilaciones.
4. Con `--tests`, ejecuta la suite sobre el original. Los tests que ya fallan ahí (dependen de una base de datos, de la red…) **se excluyen**. Los demás se repiten con los refactors que compilan y, si alguno falla, se busca igual qué refactor lo rompe.
5. Mide la cobertura con JaCoCo en la ejecución sobre el original: qué porcentaje de las líneas de cada método refactorizado ejecuta algún test. No hay que cambiar la configuración del proyecto. JaCoCo se descarga la primera vez de Maven Central.

## Resultado

`data/validation[_<run-id>]_<proyecto>.csv`, una fila por refactor:

| Columna | Significado |
|---|---|
| `project`, `commit`, `technique`, `file`, `signature` | Identifican el refactor |
| `cc_before`, `cc_after` | CC antes y después, según el bucle |
| `cc_total`, `new_methods` | CC medida de nuevo con **todos** los métodos que añade, y cuántos son. En ejecuciones anteriores al log v2, los métodos añadidos con técnicas distintas de Extract Method no se contaban: aquí `cc_total` es mayor que `cc_after` |
| `compiles` | `sí`, `no` o vacío (no se ha podido comprobar: se apoya en otro refactor que no compila) |
| `covered_pct` | % de líneas del método original que ejecuta algún test |
| `tests_pass` | `sí`, `no` o vacío (sin `--tests` o no compila) |
| `detail` | Error de compilación o tests que rompe |

Los tests excluidos quedan en `…_tests_excluidos.txt`. El resumen por técnica cuenta como **validados** los refactors que compilan, que ejecuta algún test y que no rompen ninguno.

## Limitaciones

Para la sección de amenazas a la validez:

- **Compilar no demuestra que el comportamiento sea el mismo**, y pasar los tests solo lo respalda en los métodos que esos tests ejecutan. Un refactor con `tests_pass = sí` y `covered_pct` 0 no está validado.
- **La cobertura dice que el método se ejecuta, no que se compruebe su resultado.**
- **Los proyectos sin tests, o cuyos tests necesitan servicios externos, solo se pueden validar por compilación.** El número de tests excluidos indica cuánto pesa esta limitación.
- Un test inestable puede señalar a un refactor inocente. Como la búsqueda repite los tests en cada paso, solo se le atribuye si falla todas las veces.
- Si el proyecto ya usa JaCoCo en su build, los dos agentes pueden interferir y dejar la cobertura vacía.
- No se generan tests nuevos para los métodos sin cobertura.
