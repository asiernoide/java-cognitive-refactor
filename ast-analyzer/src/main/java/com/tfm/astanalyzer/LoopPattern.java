package com.tfm.astanalyzer;

import com.github.javaparser.ast.Node;
import com.github.javaparser.ast.body.VariableDeclarator;
import com.github.javaparser.ast.expr.*;
import com.github.javaparser.ast.stmt.*;

import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Optional;
import java.util.Set;

/**
 * Patrón de stream/lambda en el que encaja un foreach. Cada bucle encaja como mucho en uno.
 *
 * En los tres, el cuerpo solo puede tener sentencias simples (ver isSimpleStatement) y,
 * opcionalmente, un if de guarda sin else. La acumulación decide: `total += n` es REDUCE
 * aunque sea la única sentencia.
 */
enum LoopPattern {
    /**
     * Una única sentencia simple que no acumula.
     *   for (User u : users) { result.add(u.getName()); }
     *   → users.stream().map(User::getName).collect(toList())
     */
    MAP,
    /**
     * Un único if de guarda con una única sentencia simple que no acumula.
     *   for (User u : users) { if (u.isActive()) result.add(u); }
     *   → users.stream().filter(User::isActive).collect(toList())
     */
    FILTER_MAP,
    /**
     * Acumula en una variable declarada fuera del bucle; una o dos sentencias simples en
     * total, con o sin guarda.
     *   for (int n : numbers) { if (n > 0) total += n; }
     *   → numbers.stream().filter(n -> n > 0).reduce(0, Integer::sum)
     */
    REDUCE,
    NONE;

    static LoopPattern of(ForEachStmt loop) {
        List<Statement> body = statementsOf(loop.getBody());
        List<Statement> simple = new ArrayList<>();
        IfStmt guard = null;
        for (Statement s : body) {
            if (s instanceof IfStmt ifStmt) {
                if (guard != null || ifStmt.getElseStmt().isPresent()) return NONE;
                guard = ifStmt;
                simple.addAll(statementsOf(ifStmt.getThenStmt()));
            } else {
                simple.add(s);
            }
        }
        if (simple.isEmpty() || simple.size() > 2
                || !simple.stream().allMatch(LoopPattern::isSimpleStatement)) {
            return NONE;
        }
        if (accumulates(loop, simple, guard)) return REDUCE;
        if (body.size() != 1 || simple.size() != 1) return NONE;
        return guard == null ? MAP : FILTER_MAP;
    }

    /** Sentencias de un cuerpo (con o sin llaves), sin contar los `;` sueltos. */
    static List<Statement> statementsOf(Statement body) {
        List<Statement> statements = body instanceof BlockStmt block ? block.getStatements() : List.of(body);
        return statements.stream().filter(s -> !(s instanceof EmptyStmt)).toList();
    }

    /**
     * Sentencia simple: una expresión o la declaración de una variable local, sin
     * estructuras de control dentro (tampoco en una lambda). Deja fuera bucles, if,
     * try, switch, return, throw, break y continue, que no caben en un map o un filter.
     */
    private static boolean isSimpleStatement(Statement s) {
        return s instanceof ExpressionStmt && s.findFirst(Node.class, LoopPattern::isControlFlow).isEmpty();
    }

    /** Estructuras de control que impiden convertir un cuerpo directamente en un stream. */
    static boolean isControlFlow(Node n) {
        return n instanceof IfStmt || n instanceof ForStmt || n instanceof ForEachStmt
                || n instanceof WhileStmt || n instanceof DoStmt || n instanceof TryStmt
                || n instanceof SwitchStmt || n instanceof SwitchExpr;
    }

    /**
     * True si alguna sentencia acumula en una variable (o campo) declarada fuera del
     * bucle. No cuenta una variable que use otra sentencia del cuerpo: el índice de
     * `a[i] = x; i++;` avanza con el bucle, pero no es su resultado.
     */
    private static boolean accumulates(ForEachStmt loop, List<Statement> simple, IfStmt guard) {
        Set<String> declaredInLoop = new HashSet<>();
        loop.findAll(VariableDeclarator.class).forEach(v -> declaredInLoop.add(v.getNameAsString()));
        for (Statement s : simple) {
            Optional<String> target = accumulationTarget((ExpressionStmt) s, guard);
            if (target.isPresent() && !declaredInLoop.contains(target.get())
                    && simple.stream().noneMatch(other -> other != s && mentions(other, target.get()))) {
                return true;
            }
        }
        return false;
    }

    /**
     * Variable en la que acumula una sentencia: `x += e` (o cualquier asignación
     * compuesta), `x++`, `x = … x …` (p. ej. Math.max(x, e)) y el máximo o mínimo
     * escrito con guarda, `if (e > x) x = e`.
     */
    private static Optional<String> accumulationTarget(ExpressionStmt statement, IfStmt guard) {
        Expression e = statement.getExpression();
        if (e instanceof UnaryExpr unary) {
            return switch (unary.getOperator()) {
                case PREFIX_INCREMENT, PREFIX_DECREMENT, POSTFIX_INCREMENT, POSTFIX_DECREMENT ->
                        variableName(unary.getExpression());
                default -> Optional.empty();
            };
        }
        if (!(e instanceof AssignExpr assign)) return Optional.empty();
        return variableName(assign.getTarget()).filter(name ->
                assign.getOperator() != AssignExpr.Operator.ASSIGN
                        || mentions(assign.getValue(), name)
                        || comparesWith(guard, name));
    }

    /** Nombre de una variable (`x`) o de un campo propio (`this.x`); vacío en `a[i]` u `o.x`. */
    private static Optional<String> variableName(Expression e) {
        if (e instanceof NameExpr name) return Optional.of(name.getNameAsString());
        if (e instanceof FieldAccessExpr field && field.getScope() instanceof ThisExpr) {
            return Optional.of(field.getNameAsString());
        }
        return Optional.empty();
    }

    private static boolean mentions(Node node, String variable) {
        return node.findFirst(Expression.class,
                e -> variableName(e).filter(variable::equals).isPresent()).isPresent();
    }

    /** True si la guarda compara (<, <=, >, >=) algo con la variable. */
    private static boolean comparesWith(IfStmt guard, String variable) {
        return guard != null && guard.getCondition().findFirst(BinaryExpr.class, b ->
                switch (b.getOperator()) {
                    case LESS, LESS_EQUALS, GREATER, GREATER_EQUALS -> mentions(b, variable);
                    default -> false;
                }).isPresent();
    }
}
