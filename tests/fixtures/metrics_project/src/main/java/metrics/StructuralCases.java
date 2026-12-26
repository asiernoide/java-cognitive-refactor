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
