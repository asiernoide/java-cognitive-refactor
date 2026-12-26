package metrics;

import java.util.List;

/**
 * Casos de referencia de las métricas estructurales (docs/ast-metrics.md).
 * Los valores esperados están en tests/test_analyzer.py.
 */
public class StructuralCases {

    // --- Colapsar ifs con && -------------------------------------------------

    public void collapsible(boolean a, boolean b) {
        if (a) {
            if (b) {
                work();
            }
        }
    }

    public void innerElse(boolean a, boolean b) {
        if (a) {
            if (b) {
                work();
            } else {
                work();
            }
        }
    }

    public void codeBetween(boolean a, boolean b) {
        if (a) {
            work();
            if (b) {
                work();
            }
        }
    }

    public void outerElse(boolean a, boolean b) {
        if (a) {
            if (b) {
                work();
            }
        } else {
            work();
        }
    }

    public void bothElse(boolean a, boolean b) {
        if (a) {
            if (b) {
                work();
            } else {
                work();
            }
        } else {
            work();
        }
    }

    public void chainInElseIf(boolean a, boolean b, boolean c) {
        if (a) {
            work();
        } else if (b) {
            if (c) {
                work();
            }
        }
    }

    public void ifsInsideLambda(List<Integer> xs, boolean a) {
        xs.forEach(x -> {
            if (a) {
                if (x > 0) {
                    work();
                }
            }
        });
    }

    public Runnable ifsInsideAnonymousClass(boolean a, boolean b) {
        return new Runnable() {
            @Override
            public void run() {
                if (a) {
                    if (b) {
                        work();
                    }
                }
            }
        };
    }

    public void ifsInsideSynchronizedAndLabel(boolean a, boolean b) {
        synchronized (this) {
            block:
            {
                if (a) {
                    if (b) {
                        break block;
                    }
                }
            }
        }
    }

    public void ifAroundSwitch(int k, boolean a, boolean b, boolean c) {
        if (a) {
            switch (k) {
                case 1:
                    if (b) {
                        if (c) {
                            work();
                        }
                    }
                    break;
                default:
                    work();
            }
        }
    }

    public void elseIfIsFlat(boolean a, boolean b, boolean c) {
        if (a) {
            work();
        } else if (b) {
            work();
        } else if (c) {
            work();
        }
    }

    public void ifsInsideSwitchAndCatch(int k, boolean a, boolean b) {
        switch (k) {
            case 1:
                if (a) {
                    if (b) {
                        work();
                    }
                }
                break;
            default:
                break;
        }
        try {
            work();
        } catch (RuntimeException e) {
            if (a) {
                if (b) {
                    work();
                }
            }
        }
    }

    // --- Bucles candidatos a streams ----------------------------------------

    public void mapLoop(List<String> in, List<String> out) {
        for (String s : in) {
            out.add(s.trim());
        }
    }

    public void filterMapLoop(List<String> in, List<String> out) {
        for (String s : in) {
            if (s != null) {
                out.add(s);
            }
        }
    }

    public int reduceWithGuard(List<Integer> numbers) {
        int total = 0;
        for (int n : numbers) {
            if (n > 0) total += n;
        }
        return total;
    }

    public void notAccumulating(List<Integer> xs) {
        for (int n : xs) {
            if (n > 0) {
                work();
            }
            work();
        }
    }

    public void nestedLoopIsNotMap(List<List<Integer>> rows) {
        for (List<Integer> row : rows) {
            for (int x : row) {
                if (x > 0) {
                    work();
                } else {
                    work();
                }
            }
        }
    }

    public void blockInsideFilterIsNotSimple(List<Integer> xs) {
        for (int n : xs) {
            if (n > 0) {
                work();
                work();
                work();
            }
        }
    }

    // Reduce: una o dos sentencias simples y una acumulación fuera del bucle.

    private int field;

    public int sumAndCount(List<Integer> xs) {
        int sum = 0;
        int count = 0;
        for (int x : xs) {
            sum += x;
            count++;
        }
        return sum + count;
    }

    public int onlySum(List<Integer> xs) {
        int sum = 0;
        for (int x : xs) sum += x;
        return sum;
    }

    public int derivedValueWithGuard(List<Integer> xs) {
        int total = 0;
        for (int x : xs) {
            int twice = x * 2;
            if (twice > 0) {
                total += twice;
            }
        }
        return total;
    }

    public int maxWithGuard(List<Integer> xs) {
        int max = 0;
        for (int x : xs) {
            if (x > max) {
                max = x;
            }
        }
        return max;
    }

    public int maxWithCall(List<Integer> xs) {
        int max = 0;
        for (int x : xs) {
            max = Math.max(max, x);
        }
        return max;
    }

    public void accumulatesInField(List<Integer> xs) {
        for (int x : xs) {
            this.field += x;
        }
    }

    // No son reduce.

    public void indexIsNotTheResult(List<Integer> xs, int[] out) {
        int i = 0;
        for (int x : xs) {
            out[i] = x;
            i++;
        }
    }

    public void accumulatesInsideTheLoop(List<int[]> rows) {
        for (int[] row : rows) {
            int local = row[0];
            local += 1;
        }
    }

    public int accumulationWithElse(List<Integer> xs) {
        int total = 0;
        for (int x : xs) {
            if (x > 0) {
                total += x;
            } else {
                total -= x;
            }
        }
        return total;
    }

    // No son map ni filter+map: el cuerpo no es una sentencia simple.

    public int returnIsNotMap(List<Integer> xs) {
        for (int x : xs) {
            return x;
        }
        return 0;
    }

    public void tryIsNotMap(List<Integer> xs) {
        for (int x : xs) {
            try {
                work();
            } catch (RuntimeException e) {
                work();
            }
        }
    }

    public int breakIsNotFilterMap(List<Integer> xs) {
        for (int x : xs) {
            if (x > 0) {
                break;
            }
        }
        return 0;
    }

    public void emptyBodyIsNotMap(List<Integer> xs) {
        for (int x : xs) ;
    }

    public void straySemicolonsDoNotCount(List<String> in, List<String> out) {
        for (String s : in) {
            out.add(s.trim());;
        }
    }

    // --- Contadores ----------------------------------------------------------

    public int counters(int a, int b, int c) {
        try {
            a++;
        } catch (RuntimeException e) {
            return -1;
        }
        switch (b) {
            case 1:
                return 1;
            case 2:
                return 2;
            default:
                break;
        }
        if (c > 0) {
            return 3;
        } else {
            return 4;
        }
    }

    public int loopBodies(List<Integer> xs) {
        int total = 0;
        for (int x : xs) {
            total += x;
            total *= 2;
            total -= 1;
        }
        for (int x : xs) {
            total += x;
        }
        return total;
    }

    private static void work() {
    }
}
