package metrics;

import java.util.List;

/**
 * Casos de referencia de Cognitive Complexity (especificación de SonarSource,
 * G. Ann Campbell). Los comentarios marcan cada incremento; el total esperado
 * de cada método está en tests/test_analyzer.py.
 */
public class CognitiveCases {

    public int plain(int a) {
        return a + 1;
    }

    public void ifOnly(boolean a) {
        if (a) {                                   // +1
            work();
        }
    }

    public void ifElse(boolean a) {
        if (a) {                                   // +1
            work();
        } else {                                   // +1
            work();
        }
    }

    public void elseIfElse(boolean a, boolean b) {
        if (a) {                                   // +1
            work();
        } else if (b) {                            // +1
            work();
        } else {                                   // +1
            work();
        }
    }

    public void nestedIfs(boolean a, boolean b, boolean c) {
        if (a) {                                   // +1
            if (b) {                               // +2 (nesting 1)
                if (c) {                           // +3 (nesting 2)
                    work();
                }
            }
        }
    }

    public void elseNesting(boolean a, boolean b) {
        if (a) {                                   // +1
            work();
        } else {                                   // +1
            if (b) {                               // +2 (dentro del else)
                work();
            }
        }
    }

    public void loops(int n) {
        for (int i = 0; i < n; i++) {              // +1
            while (n > i) {                        // +2
                do {                               // +3
                    n--;
                } while (n > 10);
            }
        }
    }

    /** Ejemplo de la especificación: 7. */
    public int sumOfPrimes(int max) {
        int total = 0;
        OUT:
        for (int i = 1; i <= max; ++i) {           // +1
            for (int j = 2; j < i; ++j) {          // +2
                if (i % j == 0) {                  // +3
                    continue OUT;                  // +1
                }
            }
            total += i;
        }
        return total;
    }

    /** Ejemplo de la especificación: 1 (los case no suman). */
    public String getWords(int number) {
        switch (number) {                          // +1
            case 1:
                return "one";
            case 2:
                return "a couple";
            case 3:
                return "a few";
            default:
                return "lots";
        }
    }

    public void switchNested(boolean a, int b) {
        if (a) {                                   // +1
            switch (b) {                           // +2
                case 1:
                    work();
                    break;
                default:
                    break;
            }
        }
    }

    public void logicalSequences(boolean a, boolean b, boolean c, boolean d, boolean e, boolean f) {
        if (a && b && c || d || e && f) {          // +1 if, +1 &&, +1 ||, +1 &&
            work();
        }
    }

    public boolean mixedOperators(boolean a, boolean b, boolean c, boolean d) {
        return a && b || c && d;                   // +1 &&, +1 ||, +1 &&
    }

    public void negatedGroup(boolean a, boolean b, boolean c) {
        if (a && !(b && c)) {                      // +1 if, +1 &&, +1 && (secuencia nueva)
            work();
        }
    }

    public int ternaryNested(boolean a, boolean b) {
        return a ? (b ? 1 : 2) : 3;                // +1, +2
    }

    public void multiCatch() {
        try {
            work();
        } catch (IllegalStateException e) {        // +1
            work();
        } catch (RuntimeException e) {             // +1
            work();
        }
    }

    /** Ejemplo de la especificación: 9. */
    public void tryCatchNesting(boolean c1, boolean c2) {
        try {
            if (c1) {                              // +1
                for (int i = 0; i < 10; i++) {     // +2
                    while (c2) {                   // +3
                        c2 = false;
                    }
                }
            }
        } catch (IllegalStateException | IllegalArgumentException e) {  // +1
            if (c2) {                              // +2
                work();
            }
        }
    }

    public int labeledBreak(int[][] grid) {
        int found = 0;
        outer:
        for (int[] row : grid) {                   // +1
            for (int v : row) {                    // +2
                if (v < 0) {                       // +3
                    break outer;                   // +1
                }
                found++;
            }
        }
        return found;
    }

    public void plainBreak(int[] values) {
        for (int v : values) {                     // +1
            if (v < 0) {                           // +2
                break;                             // +0 (sin etiqueta)
            }
        }
    }

    public void lambdaNesting(boolean flag) {
        Runnable r = () -> {
            if (flag) {                            // +2 (la lambda anida)
                work();
            }
        };
        r.run();
    }

    public void lambdaInLoop(List<String> items) {
        for (String s : items) {                   // +1
            items.forEach(i -> {
                if (i == null) {                   // +3 (bucle + lambda)
                    work();
                }
            });
        }
    }

    public Runnable anonymousClass(boolean flag) {
        return new Runnable() {
            @Override
            public void run() {
                if (flag) {                        // +2 (la clase anónima anida)
                    work();
                }
            }
        };
    }

    public void localClass(boolean flag) {
        class Local {
            void check() {
                if (flag) {                        // +2 (la clase local anida)
                    work();
                }
            }
        }
        new Local().check();
    }

    private static void work() {
    }
}
