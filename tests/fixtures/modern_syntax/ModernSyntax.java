package modern;

/** Sintaxis de Java 14+ que el proyecto debe aceptar (pom.xml declara Java 17). */
public class ModernSyntax {

    record Point(int x, int y) {
    }

    public int switchExpression(int k) {
        int r = switch (k) {                       // +1
            case 1 -> 10;
            case 2 -> 20;
            default -> 0;
        };
        return r;
    }

    public int patternMatching(Object o) {
        if (o instanceof String s && !s.isEmpty()) {   // +1 if, +1 &&
            return s.length();
        }
        return 0;
    }
}
