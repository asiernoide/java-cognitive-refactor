package com.tfm.astanalyzer;

import com.github.javaparser.ast.Node;
import com.github.javaparser.ast.body.CallableDeclaration;
import com.github.javaparser.ast.expr.BinaryExpr;
import com.github.javaparser.ast.expr.ConditionalExpr;
import com.github.javaparser.ast.expr.MethodCallExpr;
import com.github.javaparser.ast.stmt.*;

/**
 * Métricas estructurales de un método, calculadas en un solo recorrido del AST.
 *
 * Baja por TODOS los nodos: también cuenta lo que hay en los bloques de un case o de un
 * catch, en las lambdas y en las clases anónimas. Las definiciones están en
 * docs/ast-metrics.md; la complejidad cognitiva la calcula CognitiveComplexityVisitor.
 */
final class MetricsVisitor {

    private final MethodMetrics m;
    /** Si en el cuerpo del foreach que se está recorriendo hay alguna estructura de control. */
    private boolean controlFlowInForeach;

    MetricsVisitor(MethodMetrics metrics) {
        this.m = metrics;
    }

    void visit(CallableDeclaration<?> method) {
        m.cyclomatic_complexity = 1; // V(G) = 1 + puntos de decisión
        visit(method, 0);
    }

    /** @param ifDepth número de if que contienen al nodo, sin contar los else-if en cadena */
    private void visit(Node node, int ifDepth) {
        if (node instanceof Statement && !(node instanceof BlockStmt) && !(node instanceof EmptyStmt)) {
            m.statement_count++;
        }
        if (LoopPattern.isControlFlow(node)) controlFlowInForeach = true;

        if (node instanceof IfStmt n) {
            visitIf(n, ifDepth);
            return;
        }
        if (node instanceof ForEachStmt n) {
            visitForEach(n, ifDepth);
            return;
        }
        if (node instanceof ForStmt n)              visitLoop(n.getBody());
        else if (node instanceof WhileStmt n)       visitLoop(n.getBody());
        else if (node instanceof DoStmt n)          visitLoop(n.getBody());
        else if (node instanceof SwitchEntry n)     visitCase(n);
        else if (node instanceof CatchClause) {
            m.branch_count++;
            m.cyclomatic_complexity++;
        }
        else if (node instanceof ConditionalExpr)   m.cyclomatic_complexity++;
        else if (node instanceof BinaryExpr n) {
            // cada operador cuenta 1, sin colapsar cadenas
            if (n.getOperator() == BinaryExpr.Operator.AND || n.getOperator() == BinaryExpr.Operator.OR) {
                m.cyclomatic_complexity++;
            }
        }
        else if (node instanceof ReturnStmt)        m.return_count++;
        else if (node instanceof TryStmt)           m.try_catch_count++;
        else if (node instanceof MethodCallExpr)    m.method_invocations++;

        for (Node child : node.getChildNodes()) {
            visit(child, ifDepth);
        }
    }

    private void visitIf(IfStmt n, int ifDepth) {
        int inside = ifDepth + 1;
        m.max_if_nesting = Math.max(m.max_if_nesting, inside);
        m.cyclomatic_complexity++;
        m.branch_count++;                                   // rama if
        if (n.getElseStmt().isPresent()) m.branch_count++;  // rama else
        countChain(n);

        visit(n.getCondition(), ifDepth);
        visit(n.getThenStmt(), inside);
        // El else-if directo NO suma profundidad (es un bloque plano)
        n.getElseStmt().ifPresent(e -> visit(e, e instanceof IfStmt ? ifDepth : inside));
    }

    /**
     * Cadenas de if: un if cuyo then contiene SOLO otro if. Hay dos variantes.
     *
     * Colapsable con && (nested_if_chains): ninguno de los dos if tiene else.
     *   if (a) {
     *       if (b) { st1; }   <-- equivale exactamente a if(a && b)
     *   }
     *
     * Con else en el if interior (nested_if_chains_with_else): NO colapsable, candidata a
     * Extract Method.
     *   if (a) {
     *       if (b) { st1; }
     *       else   { st2; }   <-- st2 se ejecuta cuando a=true y b=false;
     *   }                         colapsar con && eliminaría ese caso
     *
     * Si solo tiene else el if EXTERIOR tampoco se puede colapsar, y no cuenta en ninguna:
     *   if (a) {
     *       if (b) { st1; }
     *   } else { st2; }       <-- con a=true y b=false no se ejecuta nada, pero
     *                             if(a && b) st1; else st2; ejecutaría st2
     *
     * Tampoco se cuenta si hay statements entre el if exterior y el interior.
     */
    private void countChain(IfStmt outer) {
        var then = LoopPattern.statementsOf(outer.getThenStmt());
        if (then.size() != 1 || !(then.get(0) instanceof IfStmt inner)) return;
        if (inner.getElseStmt().isPresent())      m.nested_if_chains_with_else++;
        else if (outer.getElseStmt().isEmpty())   m.nested_if_chains++;
    }

    private void visitForEach(ForEachStmt n, int ifDepth) {
        visitLoop(n.getBody());
        m.foreach_count++;
        switch (LoopPattern.of(n)) {
            case MAP        -> m.map_candidate_loops++;
            case FILTER_MAP -> m.filter_map_candidate_loops++;
            case REDUCE     -> m.reduce_candidate_loops++;
            case NONE       -> { }
        }
        visit(n.getVariable(), ifDepth);
        visit(n.getIterable(), ifDepth);
        // Un foreach es simple si en su cuerpo no hay estructuras de control
        controlFlowInForeach = false;
        visit(n.getBody(), ifDepth);
        if (!controlFlowInForeach) m.simple_foreach_count++;
        controlFlowInForeach = true; // para el foreach que lo contenga, este es una
    }

    /** Punto de decisión y tamaño del cuerpo, comunes a los cuatro tipos de bucle. */
    private void visitLoop(Statement body) {
        m.cyclomatic_complexity++;
        m.loop_body_max_statements = Math.max(m.loop_body_max_statements,
                LoopPattern.statementsOf(body).size());
    }

    /**
     * Cada palabra `case` (sin default) de una sentencia o expresión switch, no cada
     * constante: `case 1, 2 ->` suma 1, igual que en el ComplexityVisitor de sonar-java.
     */
    private void visitCase(SwitchEntry n) {
        if (n.getLabels().isEmpty()) return;
        m.switch_case_count++;
        m.branch_count++;
        m.cyclomatic_complexity++;
    }
}
