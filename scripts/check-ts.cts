// Parse exact TypeScript/TSX bytes; strict project types are checked separately.
import fs = require('node:fs');
import ts = require('typescript');
const inputs = process.argv.slice(2);
if (!inputs.length) throw new Error('Expected TypeScript inputs');
let failed = false;
for (const name of inputs) {
  const source = fs.readFileSync(name, 'utf8');
  const result = ts.transpileModule(source, {
    fileName: name,
    reportDiagnostics: true,
    compilerOptions: {target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX},
  });
  const diagnostics = result.diagnostics || [];
  process.stderr.write(
    ts.formatDiagnosticsWithColorAndContext(diagnostics, {
      getCurrentDirectory: () => process.cwd(),
      getCanonicalFileName: (name) => name,
      getNewLine: () => '\n',
    }),
  );
  failed ||= diagnostics.some((diagnostic) => diagnostic.category === ts.DiagnosticCategory.Error);
}
process.exitCode = failed ? 1 : 0;
