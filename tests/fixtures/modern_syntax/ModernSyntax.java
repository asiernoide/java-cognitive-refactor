package modern;

/**
 * Sintaxis de Java 12-17 que el proyecto debe aceptar (pom.xml declara Java 17).
 * Los comentarios marcan los incrementos de Cognitive Complexity de sonar-java; los totales
 * están en tests/test_analyzer.py.
 */
public class ModernSyntax {

    record Point(int x, int y) {
        int clampedX(int max) {
            if (x > max) {                         // +1
                return max;
            }
            return x;
        }
    }

    sealed interface Shape permits Circle {
    }

    record Circle(int radius) implements Shape {
    }

    public int switchExpression(int k) {
        int r = switch (k) {
            case 1 -> 10;
            case 2 -> 20;
            default -> 0;
        };
        return r;
    }

    /** `case 1, 2` es una sola etiqueta y `yield` no suma. */
    public String groupedCases(int k) {
        return switch (k) {
            case 1, 2 -> "few";
            case 3 -> {
                String s = "three";
                yield s;
            }
            default -> "many";
        };
    }

    /** Una sentencia switch con flechas es un switch normal. */
    public void arrowStatement(int k) {
        switch (k) {                               // +1
            case 1, 2 -> work();
            default -> work();
        }
    }

    public int patternMatching(Object o) {
        if (o instanceof String s && !s.isEmpty()) {   // +1 if, +1 &&
            return s.length();
        }
        return 0;
    }

    public String textBlock(boolean flag) {
        String text = """
                {
                  "if": "no es código"
                }
                """;
        return flag ? text : "";                   // +1
    }

    public int localRecord(int a) {
        record Pair(int left, int right) {
            int max() {
                return left > right ? left : right;    // +2 (el record local anida)
            }
        }
        return new Pair(a, 1).max();
    }

    private static void work() {
    }
}
