const ts = require(process.env.QIP_TYPESCRIPT_PATH || 'typescript');
const fs = require('node:fs');
const path = require('node:path');
const root = process.argv[2];
const files = JSON.parse(fs.readFileSync(0, 'utf8'));
const edges = [];
const unresolved = [];
// Parsing a tsconfig also lists every file it includes, so do it once per config.
const optionsByConfig = new Map();
function optionsFor(configPath) {
  if (!optionsByConfig.has(configPath)) {
    let options = { allowJs: true, moduleResolution: ts.ModuleResolutionKind.Bundler };
    if (configPath) {
      const config = ts.readConfigFile(configPath, ts.sys.readFile);
      if (!config.error) options = ts.parseJsonConfigFileContent(config.config, ts.sys, path.dirname(configPath)).options;
    }
    optionsByConfig.set(configPath, options);
  }
  return optionsByConfig.get(configPath);
}
for (const rel of files) {
  const source = path.join(root, rel);
  const configPath = ts.findConfigFile(path.dirname(source), ts.sys.fileExists, 'tsconfig.json');
  const options = optionsFor(configPath);
  const content = fs.readFileSync(source, 'utf8');
  const ast = ts.createSourceFile(source, content, ts.ScriptTarget.Latest, true, rel.endsWith('x') ? ts.ScriptKind.TSX : rel.endsWith('.js') ? ts.ScriptKind.JS : ts.ScriptKind.TS);
  const specs = [];
  function visit(node) {
    if ((ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) && node.moduleSpecifier && ts.isStringLiteral(node.moduleSpecifier)) specs.push(node.moduleSpecifier.text);
    if (ts.isCallExpression(node) && node.arguments.length === 1 && ts.isStringLiteral(node.arguments[0]) && (node.expression.kind === ts.SyntaxKind.ImportKeyword || node.expression.getText(ast) === 'require')) specs.push(node.arguments[0].text);
    ts.forEachChild(node, visit);
  }
  visit(ast);
  for (const spec of specs) {
    const resolved = ts.resolveModuleName(spec, source, options, ts.sys).resolvedModule;
    if (resolved && path.resolve(resolved.resolvedFileName).startsWith(path.resolve(root) + path.sep)) edges.push([rel, path.relative(root, resolved.resolvedFileName).split(path.sep).join('/')]);
    else if (spec.startsWith('.') || spec.startsWith('@/')) unresolved.push(`${rel} -> ${spec}`);
  }
}
process.stdout.write(JSON.stringify({edges, unresolved}));
