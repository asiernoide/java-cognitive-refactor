package com.tfm.astanalyzer;

import com.github.javaparser.ast.CompilationUnit;
import com.google.gson.Gson;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.io.PrintStream;
import java.io.UncheckedIOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;

/**
 * Modo `serve`: atiende peticiones hasta que se cierra la entrada.
 *
 * Cada línea de entrada es un JSON con `anchor` (línea, firma o --all) y el código, en
 * `source` o en el fichero `file`. Por cada una se escribe una línea: {"result": ...} o
 * {"error": "..."}. Entrada y salida van en UTF-8, sea cual sea el sistema.
 */
final class AnalyzerServer {

    private AnalyzerServer() { }

    static void run(InputStream in, OutputStream out) {
        Gson gson = new Gson();
        PrintStream answers = new PrintStream(out, true, StandardCharsets.UTF_8);
        try (BufferedReader requests = new BufferedReader(new InputStreamReader(in, StandardCharsets.UTF_8))) {
            for (String line = requests.readLine(); line != null; line = requests.readLine()) {
                answers.println(gson.toJson(answer(gson, line)));
            }
        } catch (IOException e) {
            throw new UncheckedIOException(e);
        }
    }

    private static JsonObject answer(Gson gson, String line) {
        JsonObject answer = new JsonObject();
        try {
            JsonObject request = JsonParser.parseString(line).getAsJsonObject();
            CompilationUnit cu = request.has("source")
                    ? ASTAnalyzer.parse(request.get("source").getAsString())
                    : ASTAnalyzer.parse(Path.of(request.get("file").getAsString()));
            answer.add("result", gson.toJsonTree(ASTAnalyzer.analyze(cu, request.get("anchor").getAsString())));
        } catch (ASTAnalyzer.MethodNotFoundException e) {
            answer.addProperty("error", e.getMessage());
        } catch (Exception | StackOverflowError e) { // un código que no se puede leer no para el servidor
            answer.addProperty("error", "Error al parsear el archivo: "
                    + (e.getMessage() == null ? e.toString() : e.getMessage()));
        }
        return answer;
    }
}
