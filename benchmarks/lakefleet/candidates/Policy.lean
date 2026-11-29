import Lean
import Submitted

open Lean Elab Command Meta in
run_cmd do
  let expected ← getConstInfo `Challenge.reference
  let actual ← getConstInfo `Submitted.answer
  let same ← liftTermElabM <| isDefEq expected.type actual.type
  let axioms ← collectAxioms `Submitted.answer
  -- Only the controller-provided policy writes the decision file.
  let decision := Json.mkObj [
    ("statement_matches", toJson same),
    ("is_theorem", toJson (match actual with | .thmInfo _ => true | _ => false)),
    ("axioms", toJson (axioms.map Name.toString))]
  liftIO <| IO.FS.writeFile ".lake/policy.json" decision.compress
