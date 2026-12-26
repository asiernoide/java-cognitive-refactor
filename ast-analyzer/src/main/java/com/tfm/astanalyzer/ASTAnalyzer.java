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
import com.github.javaparser.ast.stmt.BlockStmt;
import com.github.javaparser.ast.stmt.LocalClassDeclarationStmt;
import com.github.javaparser.ast.stmt.LocalRecordDeclarationStmt;
import com.github.javaparser.ast.expr.ObjectCreationExpr;
import com.github.javaparser.ast.body.Parameter;
import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import com.google.gson.JsonObject;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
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
 *   java -jar ast-analyzer.jar <archivo.java> --all
 *   java -jar ast-analyzer.jar scan <raiz_proyecto> [umbral]
 *
 * Donde:
 *   - <numero_linea> es un entero: se analiza el método que contiene esa línea.
 *   - <firma> es "nombreMetodo(tipo1,tipo2)" (único dentro de una clase), con
 *     prefijo de clase opcional "Clase.nombreMetodo(tipo1)". Sirve para localizar
 *     métodos tras un refactor, cuando las líneas ya no son válidas.
 *   - "--all" devuelve un JSON array con todos los métodos con cuerpo del fichero (sin
 *     los de clases anónimas o locales, que cuentan dentro del método que los contiene).
 *     Sirve para saber qué métodos añade un refactor comparando el antes y el después.
 *   - "scan <raiz_proyecto> [umbral]" recorre el proyecto (los archivos .java)
 *     y devuelve un JSON array con todos los métodos cuya cognitive_complexity
 *     supera el umbral (por defecto 15). Es la DETECCIÓN local de métodos
 *     complejos, sin necesidad de SonarQube.
 *
 * Salida (stdout):
 *   JSON con métricas estructurales del método encontrado (modos 1 y 2) o
 *   JSON con los métodos complejos y los archivos con error (modo scan).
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

    /** Parsea un fichero (UTF-8). */
    static CompilationUnit parse(Path file) throws IOException {
        return parse(new String(Files.readAllBytes(file), StandardCharsets.UTF_8));
    }

    /** Parsea código Java; si ningún nivel lo acepta, lanza el error del nivel más alto. */
    static CompilationUnit parse(String source) {
        ParseProblemException error = null;
        for (ParserConfiguration.LanguageLevel level : LANGUAGE_LEVELS) {
            StaticJavaParser.getParserConfiguration().setLanguageLevel(level);
            try {
                return StaticJavaParser.parse(source);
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

        // Modo servidor: una petición por línea, para no arrancar una JVM por medición.
        if (args.length == 1 && args[0].equals("serve")) {
            AnalyzerServer.run(System.in, System.out);
            return;
        }

        if (args.length < 2) {
            System.err.println("Uso:");
            System.err.println("  java -jar ast-analyzer.jar <archivo.java> <linea|firma>");
            System.err.println("  java -jar ast-analyzer.jar <archivo.java> --all");
            System.err.println("  java -jar ast-analyzer.jar scan <raiz_proyecto> [umbral]");
            System.err.println("  java -jar ast-analyzer.jar serve");
            System.exit(1);
        }

        String filePath = args[0];
        String anchor = args[1];

        try {
            Object result = analyze(parse(Path.of(filePath)), anchor);
            System.out.println(new GsonBuilder().setPrettyPrinting().create().toJson(result));
        } catch (MethodNotFoundException e) {
            System.err.println(e.getMessage());
            System.exit(2);
        } catch (Exception e) {
            System.err.println("Error al parsear el archivo: " + e.getMessage());
            System.exit(3);
        }
    }

    /** No hay un método, y solo uno, que corresponda a la línea o a la firma pedida. */
    static final class MethodNotFoundException extends Exception {
        MethodNotFoundException(String message) {
            super(message);
        }
    }

    /** Métricas del método que indica `anchor` (línea o firma) o, con --all, de todos. */
    static Object analyze(CompilationUnit cu, String anchor) throws MethodNotFoundException {
        if (anchor.equals(ALL_METHODS)) return analyzeAll(cu);
        Optional<CallableDeclaration<?>> method = isInteger(anchor)
                ? findByLine(cu, Integer.parseInt(anchor))
                : findBySignature(cu, anchor);
        return analyzeMethod(method.orElseThrow(
                () -> new MethodNotFoundException("No se encontró ningún método para: " + anchor)));
    }

    // -------------------------------------------------------------------------
    // ESCANEO DE PROYECTO (DETECCIÓN LOCAL DE MÉTODOS COMPLEJOS)
    // -------------------------------------------------------------------------

    /**
     * Recorre un proyecto, analiza todos sus métodos y devuelve (por stdout) un JSON
     * con los que superan el umbral de complejidad cognitiva (`methods`), cuántos
     * archivos se han leído (`files`) y cuáles no se han podido analizar (`errors`,
     * con `file` y `message`): sus métodos faltan en el resultado.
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
        List<JsonObject> errors = new ArrayList<>();
        Set<Path> files = new LinkedHashSet<>();

        for (Path sourceRoot : detectSourceRoots(root)) {
            if (!Files.isDirectory(sourceRoot)) continue;
            try (Stream<Path> paths = Files.walk(sourceRoot)) {
                paths.filter(Files::isRegularFile)
                        .filter(p -> p.toString().endsWith(".java"))
                        .filter(p -> !isTestSource(sourceRoot, p))
                        .forEach(files::add);
            } catch (IOException e) {
                errors.add(scanError(root, sourceRoot, e));
            }
        }

        for (Path file : files) {
            scanFile(root, file, threshold, gson, results, errors);
        }

        JsonObject output = new JsonObject();
        output.addProperty("files", files.size());
        output.add("methods", gson.toJsonTree(results));
        output.add("errors", gson.toJsonTree(errors));
        System.out.println(gson.toJson(output));
    }

    private static JsonObject scanError(Path root, Path path, Throwable cause) {
        String message = cause.getMessage() == null ? cause.toString() : cause.getMessage();
        JsonObject error = new JsonObject();
        error.addProperty("file", root.relativize(path).toString().replace('\\', '/'));
        error.addProperty("message", message.lines().findFirst().orElse("").strip());
        return error;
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

    private static void scanFile(Path root, Path file, int threshold, Gson gson,
                                 List<JsonObject> results, List<JsonObject> errors) {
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
        } catch (Exception | StackOverflowError e) { // el parser desborda la pila con expresiones enormes
            errors.add(scanError(root, file, e));
        }
    }

    /** Ancla que pide todos los métodos del fichero en lugar de uno. */
    private static final String ALL_METHODS = "--all";

    /** Métricas de todos los métodos con cuerpo del fichero, salvo los de clases anónimas o locales. */
    private static List<MethodMetrics> analyzeAll(CompilationUnit cu) {
        List<MethodMetrics> methods = new ArrayList<>();
        for (CallableDeclaration<?> c : collectCallables(cu)) {
            if (getBody(c).isPresent() && !isExcludedScope(c)) {
                methods.add(analyzeMethod(c));
            }
        }
        return methods;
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
    private static Optional<CallableDeclaration<?>> findBySignature(CompilationUnit cu, String signatureArg)
            throws MethodNotFoundException {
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
            StringBuilder message = new StringBuilder("Ambiguo: la firma coincide con varios métodos:");
            for (CallableDeclaration<?> m : matches) {
                int line = m.getRange().map(r -> r.begin.line).orElse(-1);
                message.append("\n  ").append(enclosingClassPath(m)).append('.').append(signature(m))
                        .append(" @ línea ").append(line);
            }
            throw new MethodNotFoundException(message.toString());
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
        m.parameter_count   = method.getParameters().size();
        m.cognitive_complexity = CognitiveComplexityVisitor.computeComplexity(method);
        new MetricsVisitor(m).visit(method);
        return m;
    }
}
