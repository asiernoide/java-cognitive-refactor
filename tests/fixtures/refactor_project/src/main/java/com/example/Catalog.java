package com.example;

import java.util.ArrayList;
import java.util.List;

/** Proyecto de ejemplo para el bucle de refactorización (tests/test_refactor_loop.py). */
public class Catalog {

    public List<String> trimAll(List<String> input) {
        List<String> result = new ArrayList<>();
        for (String value : input) {
            result.add(value.trim());
        }
        return result;
    }

    public List<String> upperAll(List<String> input) {
        List<String> result = new ArrayList<>();
        for (String value : input) {
            result.add(value.toUpperCase());
        }
        return result;
    }

    public List<String> lowerAll(List<String> input) {
        List<String> result = new ArrayList<>();
        for (String value : input) {
            result.add(value.toLowerCase());
        }
        return result;
    }

    public List<String> stripAll(List<String> input) {
        List<String> result = new ArrayList<>();
        for (String value : input) {
            result.add(value.strip());
        }
        return result;
    }

    public int countNonEmpty(List<List<Integer>> rows) {
        int count = 0;
        for (List<Integer> row : rows) {
            if (row != null) {
                if (!row.isEmpty()) {
                    count++;
                }
            }
        }
        return count;
    }

    public int countPositive(List<List<Integer>> rows) {
        int count = 0;
        for (List<Integer> row : rows) {
            if (row != null) {
                if (row.size() > 0) {
                    count++;
                }
            }
        }
        return count;
    }

    public int untouched(int a) {
        return a * 2;
    }
}
