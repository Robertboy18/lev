import Lean.Elab.ParseImportsFast
import Lean.Data.Json

open Lean

/-- Print the import modes Lake reads for a list of project modules. -/
def main (modules : List String) : IO Unit := do
  for name in modules do
    let path := String.intercalate "/" (name.splitOn ".") ++ ".lean"
    let header ← parseImports' (← IO.FS.readFile path) path
    let imports := header.imports.map fun imp => Json.mkObj [
      ("module", toJson imp.module.toString), ("exported", toJson imp.isExported),
      ("meta", toJson imp.isMeta), ("all", toJson imp.importAll)]
    IO.println (Json.mkObj [("module", toJson name), ("isModule", toJson header.isModule),
      ("imports", toJson imports)]).compress
