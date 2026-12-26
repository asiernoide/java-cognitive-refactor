package com.tfm.astanalyzer;

import com.github.javaparser.ParseProblemException;
import com.github.javaparser.ParserConfiguration;
import com.github.javaparser.StaticJavaParser;
import com.github.javaparser.ast.CompilationUnit;
import com.github.javaparser.ast.Node;
import com.github.javaparser.ast.body.CallableDeclaration;
import com.github.javaparser.ast.body.ConstructorDeclaration;
import com.github.javaparser.ast.body.EnumConstantDeclaration;
import com.github.javaparser.ast.body.MethodDeclaration;
import com.github.javaparser.ast.body.TypeDeclaration;
import com.github.javaparser.ast.body.VariableDeclarator;
import com.github.javaparser.ast.stmt.*;
import com.github.javaparser.ast.expr.AssignExpr;
import com.github.javaparser.ast.expr.BinaryExpr;
import com.github.javaparser.ast.expr.ConditionalExpr;
import com.github.javaparser.ast.expr.Expression;
import com.github.javaparser.ast.expr.FieldAccessExpr;
import com.github.javaparser.ast.expr.MethodCallExpr;
import com.github.javaparser.ast.expr.NameExpr;
import com.github.javaparser.ast.expr.ObjectCreationExpr;
import com.github.javaparser.ast.expr.SwitchExpr;
import com.github.javaparser.ast.expr.ThisExpr;
import com.github.javaparser.ast.expr.UnaryExpr;
import com.github.javaparser.ast.body.Parameter;
import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import com.google.gson.JsonObject;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Optional;
import java.util.Set;
import java.util.stream.Stream;

/**
 * Analizador de AST para métodos Java.
 *
 * Uso:
 *   java -jar ast-analyzer.jar <archivo.java> <numero_linea>
 *   java -jar ast-analyzer.jar <archivo.java> <firma>
 *   java -jar ast-analyzer.jar scan <raiz_proyecto> [umbral]
 *
 * Donde:
 *   - <numero_linea> es un entero: se analiza el método que contiene esa línea.
 *   - <firma> es "nombreMetodo(tipo1,tipo2)" (único dentro de una clase), con
 *     prefijo de clase opcional "Clase.nombreMetodo(tipo1)". Sirve para localizar
 *     métodos tras un refactor, cuando las líneas ya no son válidas.
 *   - "scan <raiz_proyecto> [umbral]" recorre el proyecto (los archivos .java)
 *     y devuelve un JSON array con todos los métodos cuya cognitive_complexity
 *     supera el umbral (por defecto 15). Es la DETECCIÓN local de métodos
 *     complejos, sin necesidad de SonarQube.
 *
 * Salida (stdout):
 *   JSON con métricas estructurales del método encontrado (modos 1 y 2) o
 *   JSON array de métodos complejos (modo scan).
 */
public class ASTAnalyzer {

    /**
     * Niveles de lenguaje con los que se intenta leer un fichero, por orden.
     *
     * Sin fijarlo, JavaParser usa Java 11 y rechaza el fichero ENTERO si contiene un
     * record, una switch expression, un instanceof con patrón o un text block. Los
     * niveles anteriores a Java 17 solo sirven de respaldo: JavaParser prohíbe usar
     * como identificador `sealed` y `permits` (desde 17) y `record` como nombre de clase
     * (desde 16), que es código válido y aparece en proyectos reales (p. ej. Tomcat).
     */
    private static final List<ParserConfiguration.LanguageLevel> LANGUAGE_LEVELS = List.of(
            ParserConfiguration.LanguageLevel.JAVA_17,
            ParserConfiguration.LanguageLevel.JAVA_16,
            ParserConfiguration.LanguageLevel.JAVA_11);

    /** Parsea un fichero; si ningún nivel lo acepta, lanza el error del nivel más alto. */
    static CompilationUnit parse(Path file) throws IOException {
        ParseProblemException error = null;
        for (ParserConfiguration.LanguageLevel level : LANGUAGE_LEVELS) {
            StaticJavaParser.getParserConfiguration().setLanguageLevel(level);
            try {
                return StaticJavaParser.parse(file);
            } catch (ParseProblemException e) {
                if (error == null) error = e;
            }
        }
        throw error;
    }

    public static void main(String[] args) {
        // Modo escaneo de proyecto: detección local de métodos complejos.
        if (args.length >= 2 && args[0].equals("scan")) {
            int threshold = 15;
            if (args.length >= 3) {
                try {
                    threshold = Integer.parseInt(args[2]);
                } catch (NumberFormatException e) {
                    System.err.println("Error: el umbral debe ser un número entero.");
                    System.exit(1);
                    return;
                }
            }
            scanProject(args[1], threshold);
            return;
        }

        if (args.length < 2) {
            System.err.println("Uso:");
            System.err.println("  java -jar ast-analyzer.jar <archivo.java> <linea|firma>");
            System.err.println("  java -jar ast-analyzer.jar scan <raiz_proyecto> [umbral]");
            System.exit(1);
        }

        String filePath = args[0];
        String anchor = args[1];

        try {
            CompilationUnit cu = parse(Path.of(filePath));

            Optional<CallableDeclaration<?>> method = isInteger(anchor)
                    ? findByLine(cu, Integer.parseInt(anchor))
                    : findBySignature(cu, anchor);

            if (method.isEmpty()) {
                System.err.println("No se encontró ningún método para: " + anchor);
                System.exit(2);
                return;
            }

            MethodMetrics metrics = analyzeMethod(method.get());

            Gson gson = new GsonBuilder().setPrettyPrinting().create();
            System.out.println(gson.toJson(metrics));

        } catch (Exception e) {
            System.err.println("Error al parsear el archivo: " + e.getMessage());
            System.exit(3);
        }
    }

    // -------------------------------------------------------------------------
    // ESCANEO DE PROYECTO (DETECCIÓN LOCAL DE MÉTODOS COMPLEJOS)
    // -------------------------------------------------------------------------

    /**
     * Recorre un proyecto, analiza todos sus métodos y devuelve (por stdout) un
     * JSON array con los que superan el umbral de complejidad cognitiva.
     * Reemplaza la detección que antes hacía SonarQube (regla S3776).
     *
     * Las raíces de fuentes se detectan automáticamente por módulo (ver
     * detectSourceRoots): cubre proyectos de un solo módulo, multi-módulo
     * (Maven/Gradle) y layouts Ant (src directa).
     */
    private static void scanProject(String projectRoot, int threshold) {
        Path root = Path.of(projectRoot);
        if (!Files.isDirectory(root)) {
            System.err.println("Error: no es un directorio: " + projectRoot);
            System.exit(1);
            return;
        }

        Gson gson = new Gson();
        List<JsonObject> results = new ArrayList<>();
        Set<Path> files = new LinkedHashSet<>();

        for (Path sourceRoot : detectSourceRoots(root)) {
            if (!Files.isDirectory(sourceRoot)) continue;
            try (Stream<Path> paths = Files.walk(sourceRoot)) {
                paths.filter(Files::isRegularFile)
                        .filter(p -> p.toString().endsWith(".java"))
                        .filter(p -> !isTestSource(sourceRoot, p))
                        .forEach(files::add);
            } catch (IOException e) {
                System.err.println("[WARN] Error al recorrer " + sourceRoot + ": " + e.getMessage());
            }
        }

        for (Path file : files) {
            scanFile(root, file, threshold, gson, results);
        }

        System.out.println(gson.toJson(results));
    }

    /**
     * Detecta las raíces de fuentes de un proyecto:
     *   - Cada directorio con descriptor de build (pom.xml, build.gradle,
     *     settings.gradle, build.xml) es un módulo.
     *   - Si el módulo tiene src/main/java → raíz de fuentes.
     *   - Si no, y src/ contiene código Java directamente (layout Ant, p.ej. moea) → src/.
     *   - Se excluyen los tests (src/test/java): el dataset original de SonarQube
     *     no incluía rutas de test, y el TFM se centra en código de producción.
     * Devuelve rutas absolutas normalizadas, sin duplicados.
     */
    private static List<Path> detectSourceRoots(Path projectRoot) {
        List<Path> moduleRoots = new ArrayList<>();
        moduleRoots.add(projectRoot);
        try (Stream<Path> paths = Files.walk(projectRoot)) {
            paths.filter(Files::isDirectory)
                    .filter(p -> !p.equals(projectRoot))
                    .filter(p -> !isBuildOrVcsPath(projectRoot, p))
                    .filter(ASTAnalyzer::hasBuildDescriptor)
                    .forEach(moduleRoots::add);
        } catch (IOException e) {
            System.err.println("[WARN] No se pudieron localizar los módulos: " + e.getMessage());
        }

        Set<Path> sourceRoots = new LinkedHashSet<>();
        for (Path m : moduleRoots) {
            Path mainJava = m.resolve("src/main/java");
            if (Files.isDirectory(mainJava)) {
                sourceRoots.add(mainJava.normalize());
            } else {
                Path src = m.resolve("src");
                if (Files.isDirectory(src) && containsJavaFile(src)) {
                    sourceRoots.add(src.normalize());
                }
            }
        }
        return new ArrayList<>(sourceRoots);
    }

    private static boolean hasBuildDescriptor(Path dir) {
        return Files.exists(dir.resolve("pom.xml"))
                || Files.exists(dir.resolve("build.gradle"))
                || Files.exists(dir.resolve("build.gradle.kts"))
                || Files.exists(dir.resolve("settings.gradle"))
                || Files.exists(dir.resolve("settings.gradle.kts"))
                || Files.exists(dir.resolve("build.xml"));
    }

    private static boolean containsJavaFile(Path dir) {
        try (Stream<Path> paths = Files.walk(dir)) {
            return paths.anyMatch(p -> Files.isRegularFile(p) && p.toString().endsWith(".java"));
        } catch (IOException e) {
            return false;
        }
    }

    /**
     * Excluye los tests en layouts Ant: cuando la raíz de fuentes es ".../src"
     * (sin src/main/java), los tests cuelgan del primer nivel "test/". Solo se
     * aplica a raíces llamadas "src" para no excluir paquetes Java llamados
     * "test" dentro de src/main/java (layout Maven/Gradle).
     */
    private static boolean isTestSource(Path sourceRoot, Path file) {
        if (!sourceRoot.getFileName().toString().equals("src")) {
            return false;
        }
        Path rel = sourceRoot.relativize(file);
        return rel.getNameCount() > 1 && rel.getName(0).toString().equals("test");
    }

    private static void scanFile(Path root, Path file, int threshold, Gson gson, List<JsonObject> results) {
        try {
            CompilationUnit cu = parse(file);
            for (CallableDeclaration<?> c : collectCallables(cu)) {
                if (getBody(c).isEmpty()) continue;
                if (isExcludedScope(c)) continue; // método de clase anónima/local (no lo reporta S3776)
                if (isExcludedMethod(c)) continue; // equals/hashCode (S3776 también los ignora)
                MethodMetrics m = analyzeMethod(c);
                if (m.cognitive_complexity > threshold) {
                    JsonObject obj = new JsonObject();
                    obj.addProperty("file", root.relativize(file).toString().replace('\\', '/'));
                    JsonObject metricsObj = (JsonObject) gson.toJsonTree(m);
                    for (var entry : metricsObj.entrySet()) {
                        obj.add(entry.getKey(), entry.getValue());
                    }
                    results.add(obj);
                }
            }
        } catch (Exception e) {
            System.err.println("[WARN] No se pudo analizar " + file + ": " + e.getMessage());
        }
    }

    /** Excluye directorios de build y control de versiones (target, .git, ...). */
    private static boolean isBuildOrVcsPath(Path root, Path file) {
        Path rel = root.relativize(file);
        for (Path part : rel) {
            String name = part.toString();
            if (name.equals(".git") || name.equals(".idea") || name.equals("target")
                    || name.equals("build") || name.equals("bin") || name.equals("dist")
                    || name.equals("out") || name.equals("node_modules")) {
                return true;
            }
        }
        return false;
    }

    private static boolean isInteger(String s) {
        if (s == null || s.isEmpty()) return false;
        for (int i = 0; i < s.length(); i++) {
            if (!Character.isDigit(s.charAt(i))) return false;
        }
        return true;
    }

    // -------------------------------------------------------------------------
    // LOCALIZACIÓN DEL MÉTODO
    // -------------------------------------------------------------------------

    /** Reúne métodos y constructores en una lista común (interfaz CallableDeclaration). */
    private static List<CallableDeclaration<?>> collectCallables(CompilationUnit cu) {
        List<CallableDeclaration<?>> all = new ArrayList<>();
        all.addAll(cu.findAll(MethodDeclaration.class));
        all.addAll(cu.findAll(ConstructorDeclaration.class));
        return all;
    }

    /**
     * Replica el criterio de SonarQube (java:S3776, shouldAnalyzeMethod): NO se
     * reportan como issues los métodos declarados dentro de clases anónimas ni de
     * clases locales (su complejidad se contabiliza dentro del método contenedor).
     * Los métodos de clases miembro anidadas con nombre SÍ se analizan.
     */
    private static boolean isExcludedScope(CallableDeclaration<?> callable) {
        Node parent = callable.getParentNode().orElse(null);
        if (parent instanceof ObjectCreationExpr oce && oce.getAnonymousClassBody().isPresent()) {
            return true; // método de clase anónima
        }
        if (parent instanceof EnumConstantDeclaration ecd && !ecd.getClassBody().isEmpty()) {
            return true; // método del cuerpo de una constante de enum
        }
        // Subir hasta la declaración de tipo contenedora más próxima: si está
        // dentro de un método (clase o record local) el método queda excluido.
        Node n = parent;
        while (n != null) {
            if (n instanceof TypeDeclaration<?> td) {
                Node container = td.getParentNode().orElse(null);
                return container instanceof LocalClassDeclarationStmt
                        || container instanceof LocalRecordDeclarationStmt;
            }
            if (n instanceof ObjectCreationExpr oce && oce.getAnonymousClassBody().isPresent()) {
                return true;
            }
            n = n.getParentNode().orElse(null);
        }
        return false;
    }

    /**
     * Replica la exclusión de SonarQube S3776 para métodos {@code equals} y
     * {@code hashCode} (SONARJAVA-4335): públicos, no estáticos y con la firma
     * canónica. Se basan en el nombre, el retorno primitivo y el tipo del
     * parámetro, ya que el analizador no resuelve símbolos.
     */
    private static boolean isExcludedMethod(CallableDeclaration<?> callable) {
        if (!(callable instanceof MethodDeclaration m)) return false;
        return isEqualsMethod(m) || isHashCodeMethod(m);
    }

    private static boolean isEqualsMethod(MethodDeclaration m) {
        if (!m.getNameAsString().equals("equals")) return false;
        if (!m.isPublic() || m.isStatic()) return false;
        if (m.getParameters().size() != 1) return false;
        if (!isPrimitiveReturn(m, "boolean")) return false;
        String type = m.getParameter(0).getType().asString().replaceAll("\\s+", "");
        return type.equals("Object") || type.equals("java.lang.Object");
    }

    private static boolean isHashCodeMethod(MethodDeclaration m) {
        if (!m.getNameAsString().equals("hashCode")) return false;
        if (!m.isPublic() || m.isStatic()) return false;
        if (!m.getParameters().isEmpty()) return false;
        return isPrimitiveReturn(m, "int");
    }

    private static boolean isPrimitiveReturn(MethodDeclaration m, String primitive) {
        return m.getType().isPrimitiveType() && m.getType().asString().equals(primitive);
    }

    /**
     * Localiza el método que contiene la línea indicada.
     * Fase 1: búsqueda exacta (si hay callables anidados, el más pequeño).
     * Fase 2: por proximidad — SonarQube a veces reporta la línea de la firma de un
     * callable multilínea que queda fuera del rango exacto.
     */
    private static Optional<CallableDeclaration<?>> findByLine(CompilationUnit cu, int targetLine) {
        List<CallableDeclaration<?>> withRange = collectCallables(cu).stream()
                .filter(m -> m.getRange().isPresent())
                .toList();

        Optional<CallableDeclaration<?>> found = withRange.stream()
                .filter(m -> {
                    int begin = m.getRange().get().begin.line;
                    int end   = m.getRange().get().end.line;
                    return targetLine >= begin && targetLine <= end;
                })
                .min((a, b) -> {
                    int sizeA = a.getRange().get().end.line - a.getRange().get().begin.line;
                    int sizeB = b.getRange().get().end.line - b.getRange().get().begin.line;
                    return Integer.compare(sizeA, sizeB);
                });

        if (found.isEmpty()) {
            found = withRange.stream()
                    .filter(m -> {
                        int begin = m.getRange().get().begin.line;
                        return begin > targetLine - 5 && begin <= targetLine + 1;
                    })
                    .min((a, b) -> {
                        int distA = Math.abs(a.getRange().get().begin.line - targetLine);
                        int distB = Math.abs(b.getRange().get().begin.line - targetLine);
                        return Integer.compare(distA, distB);
                    });
        }
        return found;
    }

    /**
     * Localiza un método por signatura "nombre(tipos)" o "Clase.nombre(tipos)".
     * El nombre + los tipos de parámetros son únicos dentro de una clase (Java no
     * permite dos métodos con el mismo nombre y tipos de parámetros en la misma
     * clase), por lo que la firma es estable ante refactorizaciones que cambian
     * las líneas.
     */
    private static Optional<CallableDeclaration<?>> findBySignature(CompilationUnit cu, String signatureArg) {
        ParsedSignature parsed = parseSignature(signatureArg);
        List<CallableDeclaration<?>> matches = new ArrayList<>();

        for (CallableDeclaration<?> c : collectCallables(cu)) {
            if (!c.getNameAsString().equals(parsed.methodName)) continue;
            if (!paramsMatch(c, parsed)) continue;
            if (parsed.className != null && !isClass(enclosingClassPath(c), parsed.className)) continue;
            if (getBody(c).isEmpty()) continue; // solo métodos con cuerpo
            matches.add(c);
        }

        if (matches.size() == 1) {
            return Optional.of(matches.get(0));
        }
        if (matches.size() > 1) {
            // Varios métodos comparten nombre y tipos de parámetros. Es el caso de
            // métodos dentro de clases anónimas/locales, que comparten la ruta de
            // clase contenedora. Se prefieren los métodos "reales" (no excluidos),
            // que son los únicos que forman parte del dataset.
            List<CallableDeclaration<?>> inScope = matches.stream()
                    .filter(m -> !isExcludedScope(m))
                    .toList();
            if (inScope.size() == 1) {
                return Optional.of(inScope.get(0));
            }
            System.err.println("Ambiguo: la firma coincide con varios métodos:");
            for (CallableDeclaration<?> m : matches) {
                int line = m.getRange().map(r -> r.begin.line).orElse(-1);
                System.err.println("  " + enclosingClassPath(m) + "." + signature(m) + " @ línea " + line);
            }
            return Optional.empty();
        }
        return Optional.empty();
    }

    /** Signatura "nombre(tipo1,tipo2)" de un callable (sin espacios). */
    private static String signature(CallableDeclaration<?> m) {
        StringBuilder sb = new StringBuilder(m.getNameAsString());
        sb.append('(');
        boolean first = true;
        for (Parameter p : m.getParameters()) {
            if (!first) sb.append(',');
            sb.append(typeOf(p));
            first = false;
        }
        sb.append(')');
        return sb.toString();
    }

    /** Tipo de un parámetro tal como se declara; los varargs, con sus puntos ("String..."). */
    private static String typeOf(Parameter p) {
        return p.getType().asString() + (p.isVarArgs() ? "..." : "");
    }

    /** true si `name` es la clase de `path` o sus últimos niveles: "Inner" y "Outer.Inner"
     *  valen para "Outer.Inner", pero no para "Outer.MyInner". */
    private static boolean isClass(String path, String name) {
        return path.equals(name) || path.endsWith("." + name);
    }

    /** Ruta de la(s) clase(s) contenedora(s), p.ej. "Outer.Inner". */
    private static String enclosingClassPath(CallableDeclaration<?> m) {
        List<String> names = new ArrayList<>();
        Optional<Node> parent = m.getParentNode();
        while (parent.isPresent()) {
            Node p = parent.get();
            if (p instanceof TypeDeclaration<?> td && td.getNameAsString() != null) {
                names.add(td.getNameAsString());
            }
            parent = p.getParentNode();
        }
        java.util.Collections.reverse(names);
        return String.join(".", names);
    }

    private static boolean paramsMatch(CallableDeclaration<?> m, ParsedSignature sig) {
        List<Parameter> params = m.getParameters();
        if (params.size() != sig.paramTypes.size()) return false;
        for (int i = 0; i < params.size(); i++) {
            if (!normalize(typeOf(params.get(i))).equals(normalize(sig.paramTypes.get(i)))) {
                return false;
            }
        }
        return true;
    }

    /** Elimina todo el espacio en blanco para comparar tipos de forma robusta. */
    private static String normalize(String s) {
        return s.replaceAll("\\s+", "");
    }

    /** Signatura parseada: prefijo de clase opcional + nombre + tipos de parámetros. */
    private record ParsedSignature(String className, String methodName, List<String> paramTypes) {}

    private static ParsedSignature parseSignature(String sig) {
        int open = sig.indexOf('(');
        if (open < 0 || !sig.endsWith(")")) {
            throw new IllegalArgumentException("Firma inválida: " + sig);
        }
        String head = sig.substring(0, open);
        String paramsStr = sig.substring(open + 1, sig.length() - 1);

        String methodName = head;
        String className = null;
        int lastDot = head.lastIndexOf('.');
        if (lastDot >= 0) {
            className = head.substring(0, lastDot);
            methodName = head.substring(lastDot + 1);
        }
        return new ParsedSignature(className, methodName, splitParams(paramsStr));
    }

    /**
     * Divide los tipos de parámetros por comas respetando la profundidad de los
     * genéricos (&lt; &gt;) y de los paréntesis (p.ej. Function&lt;String, Integer&gt;
     * o tipos funcionales), para no romper las comas internas.
     */
    private static List<String> splitParams(String paramsStr) {
        List<String> parts = new ArrayList<>();
        int angle = 0;
        int paren = 0;
        StringBuilder current = new StringBuilder();
        for (char c : paramsStr.toCharArray()) {
            if (c == '<') angle++;
            else if (c == '>') angle = Math.max(0, angle - 1);
            else if (c == '(') paren++;
            else if (c == ')') paren = Math.max(0, paren - 1);

            if (c == ',' && angle == 0 && paren == 0) {
                parts.add(current.toString().trim());
                current.setLength(0);
            } else {
                current.append(c);
            }
        }
        if (current.length() > 0) {
            parts.add(current.toString().trim());
        }
        return parts;
    }

    /**
     * Extrae el cuerpo de un método o constructor.
     * CallableDeclaration no expone getBody() directamente en la API de JavaParser;
     * cada subclase lo declara por separado con tipo de retorno distinto.
     */
    static Optional<BlockStmt> getBody(CallableDeclaration<?> callable) {
        if (callable instanceof MethodDeclaration m)      return m.getBody();
        if (callable instanceof ConstructorDeclaration c) return Optional.of(c.getBody());
        return Optional.empty();
    }

        // -------------------------------------------------------------------------
    // ANÁLISIS DEL MÉTODO
    // -------------------------------------------------------------------------

    static MethodMetrics analyzeMethod(CallableDeclaration<?> method) {
        MethodMetrics m = new MethodMetrics();

        int startLine = method.getRange().get().begin.line;
        int endLine   = method.getRange().get().end.line;

        m.method_name       = method.getNameAsString();
        m.method_start_line = startLine;
        m.method_end_line   = endLine;
        m.loc               = endLine - startLine + 1;
        m.method_signature  = signature(method);
        m.enclosing_class   = enclosingClassPath(method);

        // Complejidad cognitiva (replica local del algoritmo de SonarQube S3776)
        m.cognitive_complexity = CognitiveComplexityVisitor.computeComplexity(method);

        // Complejidad ciclomática (McCabe) y proxy de trabajo/allocaciones
        m.cyclomatic_complexity = cyclomaticComplexity(method);
        m.method_invocations = method.findAll(MethodCallExpr.class).size();

        // Recoger todos los statements del cuerpo del método
        List<Statement> allStatements = method.findAll(Statement.class);

        m.statement_count = countStatements(allStatements);
        m.branch_count    = countBranches(method);

        // Métricas de ifs anidados
        m.max_if_nesting              = computeMaxIfNesting(method);
        m.nested_if_chains            = countNestedIfChains(method, false);
        m.nested_if_chains_with_else  = countNestedIfChains(method, true);

        // Métricas de bucles foreach
        List<ForEachStmt> foreachLoops = method.findAll(ForEachStmt.class);
        m.foreach_count              = foreachLoops.size();
        m.simple_foreach_count       = countSimpleForeachLoops(foreachLoops);
        m.map_candidate_loops        = countLoops(foreachLoops, LoopPattern.MAP);
        m.filter_map_candidate_loops = countLoops(foreachLoops, LoopPattern.FILTER_MAP);
        m.reduce_candidate_loops     = countLoops(foreachLoops, LoopPattern.REDUCE);

        // Métricas adicionales
        m.return_count              = method.findAll(ReturnStmt.class).size();
        m.try_catch_count           = method.findAll(TryStmt.class).size();
        m.switch_case_count         = countSwitchCases(method);
        m.loop_body_max_statements  = computeLoopBodyMaxStatements(method);
        m.parameter_count           = method.getParameters().size();

        return m;
    }

    // -------------------------------------------------------------------------
    // CONTEO DE STATEMENTS
    // Cuenta statements "relevantes": no cuenta bloques vacíos ni el propio
    // cuerpo del método, solo los statements con contenido semántico real.
    // -------------------------------------------------------------------------

    private static int countStatements(List<Statement> statements) {
        int count = 0;
        for (Statement s : statements) {
            if (s instanceof BlockStmt)      continue; // solo el bloque contenedor
            if (s instanceof EmptyStmt)      continue; // punto y coma suelto
            count++;
        }
        return count;
    }

    // -------------------------------------------------------------------------
    // CONTEO DE RAMAS
    // Ramas = if + else + case (switch) + catch
    // -------------------------------------------------------------------------

    private static int countBranches(CallableDeclaration<?> method) {
        int count = 0;

        // if / else
        for (IfStmt ifStmt : method.findAll(IfStmt.class)) {
            count++; // rama if
            if (ifStmt.getElseStmt().isPresent()) count++; // rama else
        }

        // switch: cada case con etiqueta cuenta como una rama
        count += countSwitchCases(method);

        // catch
        count += method.findAll(CatchClause.class).size();

        return count;
    }

    // -------------------------------------------------------------------------
    // PROFUNDIDAD MÁXIMA DE IFS ANIDADOS
    // Profundidad de anidamiento de IfStmt dentro de otros IfStmt (ignorando el
    // else-if plano). Baja por TODOS los nodos del AST: los bloques de un case o de
    // un catch, los cuerpos de lambdas y las clases anónimas no son hijos Statement
    // directos, y sus if también cuentan.
    // -------------------------------------------------------------------------

    private static int computeMaxIfNesting(CallableDeclaration<?> method) {
        return getBody(method).map(body -> maxIfDepth(body, 0)).orElse(0);
    }

    private static int maxIfDepth(Node node, int depth) {
        if (node instanceof IfStmt ifStmt) {
            int inside = depth + 1;
            int max = Math.max(inside, maxIfDepth(ifStmt.getCondition(), depth));
            max = Math.max(max, maxIfDepth(ifStmt.getThenStmt(), inside));
            if (ifStmt.getElseStmt().isPresent()) {
                Statement elseStmt = ifStmt.getElseStmt().get();
                // El else-if directo NO suma profundidad (es un bloque plano)
                max = Math.max(max, maxIfDepth(elseStmt, elseStmt instanceof IfStmt ? depth : inside));
            }
            return max;
        }

        int max = depth;
        for (Node child : node.getChildNodes()) {
            max = Math.max(max, maxIfDepth(child, depth));
        }
        return max;
    }

    // -------------------------------------------------------------------------
    // CADENAS DE IFS ANIDADOS SIN STATEMENTS INTERMEDIOS
    //
    // Una cadena es un if cuyo then contiene SOLO otro if. Hay dos variantes:
    //
    // Colapsable con && (nested_if_chains): ninguno de los dos if tiene else.
    //   if (a) {
    //       if (b) { st1; }   <-- equivale exactamente a if(a && b)
    //   }
    //
    // Con else en el if interior (nested_if_chains_with_else): NO colapsable,
    // candidata a Extract Method.
    //   if (a) {
    //       if (b) { st1; }
    //       else   { st2; }   <-- st2 se ejecuta cuando a=true y b=false;
    //   }                         colapsar con && eliminaría ese caso
    //
    // Si solo tiene else el if EXTERIOR tampoco se puede colapsar, y no cuenta en
    // ninguna de las dos:
    //   if (a) {
    //       if (b) { st1; }
    //   } else { st2; }       <-- con a=true y b=false no se ejecuta nada, pero
    //                             if(a && b) st1; else st2; ejecutaría st2
    //
    // Tampoco se cuenta si hay statements entre el if exterior y el interior:
    //   if (a) {
    //       x++;              <-- código entre medias: no es cadena directa
    //       if (b) { ... }
    //   }
    //
    // @param innerWithElse  true  → cadenas cuyo if interior tiene else
    //                       false → cadenas colapsables con &&
    // -------------------------------------------------------------------------

    private static int countNestedIfChains(CallableDeclaration<?> method, boolean innerWithElse) {
        return method.findAll(IfStmt.class, outer -> {
            if (!(unwrapBlock(outer.getThenStmt()) instanceof IfStmt inner)) return false;
            return innerWithElse
                    ? inner.getElseStmt().isPresent()
                    : inner.getElseStmt().isEmpty() && outer.getElseStmt().isEmpty();
        }).size();
    }

    /**
     * Si el bloque contiene un único statement (ignorando bloques vacíos),
     * devuelve ese statement. Si no, devuelve el propio stmt.
     * Esto permite tratar "if(a) if(b)..." y "if(a) { if(b)... }" igual.
     */
    private static Statement unwrapBlock(Statement stmt) {
        if (stmt instanceof BlockStmt block) {
            List<Statement> nonEmpty = block.getStatements().stream()
                    .filter(s -> !(s instanceof EmptyStmt))
                    .toList();
            if (nonEmpty.size() == 1) {
                return nonEmpty.get(0);
            }
        }
        return stmt;
    }

    // -------------------------------------------------------------------------
    // FOREACH SIMPLES
    // Un foreach es "simple" si su cuerpo solo contiene statements básicos
    // (asignaciones, llamadas a métodos, returns) sin estructuras de control
    // anidadas (ifs, loops, try/catch). Estos son los más fácilmente
    // convertibles a stream/lambda.
    // -------------------------------------------------------------------------

    private static int countSimpleForeachLoops(List<ForEachStmt> loops) {
        int count = 0;
        for (ForEachStmt loop : loops) {
            if (isForeachSimple(loop)) count++;
        }
        return count;
    }

    private static boolean isForeachSimple(ForEachStmt loop) {
        // El cuerpo no debe contener estructuras de control anidadas. Se busca
        // en el CUERPO del bucle, no en el bucle completo: findAll incluiría el
        // propio foreach y lo marcaría siempre como no simple.
        Statement body = loop.getBody();
        boolean hasNestedControl =
                !body.findAll(IfStmt.class).isEmpty()        ||
                !body.findAll(ForStmt.class).isEmpty()       ||
                !body.findAll(ForEachStmt.class).isEmpty()   ||
                !body.findAll(WhileStmt.class).isEmpty()     ||
                !body.findAll(DoStmt.class).isEmpty()        ||
                !body.findAll(TryStmt.class).isEmpty()       ||
                !body.findAll(SwitchStmt.class).isEmpty()    ||
                !body.findAll(SwitchExpr.class).isEmpty();

        return !hasNestedControl;
    }

    // -------------------------------------------------------------------------
    // FOREACH CANDIDATOS A STREAM/LAMBDA
    //
    // Cada foreach encaja como mucho en UN patrón. En los tres, el cuerpo solo puede
    // tener sentencias simples (isSimpleStatement) y, opcionalmente, un if de guarda
    // sin else:
    //
    //   REDUCE      acumula en una variable declarada fuera del bucle; una o dos
    //               sentencias simples en total, con o sin guarda.
    //                 for (int n : numbers) { if (n > 0) total += n; }
    //                 → numbers.stream().filter(n -> n > 0).reduce(0, Integer::sum)
    //   MAP         una única sentencia simple que no acumula.
    //                 for (User u : users) { result.add(u.getName()); }
    //                 → users.stream().map(User::getName).collect(toList())
    //   FILTER_MAP  un único if de guarda con una única sentencia simple que no acumula.
    //                 for (User u : users) { if (u.isActive()) result.add(u); }
    //                 → users.stream().filter(User::isActive).collect(toList())
    //
    // La acumulación decide: `total += n` es REDUCE aunque sea la única sentencia.
    // -------------------------------------------------------------------------

    private enum LoopPattern { MAP, FILTER_MAP, REDUCE, NONE }

    private static int countLoops(List<ForEachStmt> loops, LoopPattern pattern) {
        return (int) loops.stream().filter(loop -> loopPattern(loop) == pattern).count();
    }

    private static LoopPattern loopPattern(ForEachStmt loop) {
        List<Statement> body = statementsOf(loop.getBody());
        List<Statement> simple = new ArrayList<>();
        IfStmt guard = null;
        for (Statement s : body) {
            if (s instanceof IfStmt ifStmt) {
                if (guard != null || ifStmt.getElseStmt().isPresent()) return LoopPattern.NONE;
                guard = ifStmt;
                simple.addAll(statementsOf(ifStmt.getThenStmt()));
            } else {
                simple.add(s);
            }
        }
        if (simple.isEmpty() || simple.size() > 2
                || !simple.stream().allMatch(ASTAnalyzer::isSimpleStatement)) {
            return LoopPattern.NONE;
        }
        if (accumulates(loop, simple, guard)) return LoopPattern.REDUCE;
        if (body.size() != 1 || simple.size() != 1) return LoopPattern.NONE;
        return guard == null ? LoopPattern.MAP : LoopPattern.FILTER_MAP;
    }

    /** Sentencias de un cuerpo (con o sin llaves), sin contar los `;` sueltos. */
    private static List<Statement> statementsOf(Statement body) {
        List<Statement> statements = body instanceof BlockStmt block ? block.getStatements() : List.of(body);
        return statements.stream().filter(s -> !(s instanceof EmptyStmt)).toList();
    }

    /**
     * Sentencia simple: una expresión o la declaración de una variable local, sin
     * estructuras de control dentro (tampoco en una lambda). Deja fuera bucles, if,
     * try, switch, return, throw, break y continue, que no caben en un map o un filter.
     */
    private static boolean isSimpleStatement(Statement s) {
        return s instanceof ExpressionStmt && s.findFirst(Node.class, ASTAnalyzer::isControlFlow).isEmpty();
    }

    private static boolean isControlFlow(Node n) {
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

    // -------------------------------------------------------------------------
    // COMPLEJIDAD CICLOMÁTICA (McCABE)
    // V(G) = 1 + puntos de decisión. Puntos de decisión:
    //   if, while, do, for, foreach, case (sin default), catch, ternario (?:)
    //   y cada operador lógico && / || (cada operador cuenta 1, sin colapsar).
    // -------------------------------------------------------------------------

    private static int cyclomaticComplexity(CallableDeclaration<?> method) {
        int cyclo = 1;
        cyclo += method.findAll(IfStmt.class).size();
        cyclo += method.findAll(WhileStmt.class).size();
        cyclo += method.findAll(DoStmt.class).size();
        cyclo += method.findAll(ForStmt.class).size();
        cyclo += method.findAll(ForEachStmt.class).size();
        cyclo += countSwitchCases(method);
        cyclo += method.findAll(CatchClause.class).size();
        cyclo += method.findAll(ConditionalExpr.class).size();
        for (BinaryExpr b : method.findAll(BinaryExpr.class)) {
            if (b.getOperator() == BinaryExpr.Operator.AND
                    || b.getOperator() == BinaryExpr.Operator.OR) {
                cyclo++;
            }
        }
        return cyclo;
    }

    // -------------------------------------------------------------------------
    // CONTEO DE CASE EN SWITCH
    // Cuenta todos los case (sin default) de todos los switch del método, sean
    // sentencias o expresiones. Se cuenta cada palabra `case`, no cada constante:
    // `case 1, 2 ->` suma 1, igual que en el ComplexityVisitor de sonar-java.
    // Es la única fuente de los case de branch_count, switch_case_count y la
    // ciclomática, para que las tres métricas coincidan.
    // -------------------------------------------------------------------------

    private static int countSwitchCases(CallableDeclaration<?> method) {
        return method.findAll(SwitchEntry.class, entry -> !entry.getLabels().isEmpty()).size();
    }

    // -------------------------------------------------------------------------
    // MÁXIMO DE STATEMENTS EN CUERPO DE BUCLE
    // Recorre todos los bucles (for, foreach, while, do-while) del método
    // y devuelve el número máximo de statements dentro de un mismo cuerpo.
    // Útil para discriminar bucles trivialmente convertibles a stream (1-2
    // statements) de los que requerirían una reescritura mayor.
    // -------------------------------------------------------------------------

    private static int computeLoopBodyMaxStatements(CallableDeclaration<?> method) {
        int maxStmts = 0;

        List<Statement> loopBodies = new ArrayList<>();

        for (ForEachStmt loop : method.findAll(ForEachStmt.class)) {
            loopBodies.add(loop.getBody());
        }
        for (ForStmt loop : method.findAll(ForStmt.class)) {
            loopBodies.add(loop.getBody());
        }
        for (WhileStmt loop : method.findAll(WhileStmt.class)) {
            loopBodies.add(loop.getBody());
        }
        for (DoStmt loop : method.findAll(DoStmt.class)) {
            loopBodies.add(loop.getBody());
        }

        for (Statement body : loopBodies) {
            List<Statement> stmts = body instanceof BlockStmt block
                    ? block.getStatements()
                    : List.of(body);
            int count = 0;
            for (Statement s : stmts) {
                if (!(s instanceof EmptyStmt)) {
                    count++;
                }
            }
            if (count > maxStmts) {
                maxStmts = count;
            }
        }

        return maxStmts;
    }
}
