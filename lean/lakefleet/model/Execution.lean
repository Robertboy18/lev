import Std

/-! A bounded specification. An identity represents exact equality of the named
input in the model. A digest collision, filesystem race, or incorrect runtime
descriptor is outside this model. -/
namespace LakeFleet

structure Attempt where
  generation : Nat
  action : Nat
  epoch : Nat
  deriving DecidableEq

structure Publication where
  current : Attempt
  expected : List Nat
  committed : Option (List Nat)
  deriving DecidableEq

def publish (s : Publication) (ticket : Attempt) (received : List Nat) : Publication :=
  if s.current = ticket ∧ received = s.expected ∧ s.committed = none then
    { s with committed := some received }
  else s

theorem stale_attempt (s : Publication) (t : Attempt) (xs : List Nat)
    (h : s.current ≠ t) : publish s t xs = s := by simp [publish, h]

theorem incomplete_bundle (s : Publication) (t : Attempt) (xs : List Nat)
    (h : xs ≠ s.expected) : publish s t xs = s := by simp [publish, h]

theorem committed_once (s : Publication) (t : Attempt) (xs previous : List Nat)
    (h : s.committed = some previous) : publish s t xs = s := by simp [publish, h]

theorem publish_complete (s : Publication) (h : s.committed = none) :
    (publish s s.current s.expected).committed = some s.expected := by simp [publish, h]

def cancel (subscribers : List Nat) (candidate : Nat) : List Nat :=
  subscribers.filter (· != candidate)

theorem cancel_preserves_other {other candidate : Nat} (h : other ≠ candidate)
    (subscribers : List Nat) : other ∈ cancel subscribers candidate ↔ other ∈ subscribers := by
  simp [cancel, h]

theorem cancel_removes_demand (subscribers : List Nat) (candidate : Nat) :
    candidate ∉ cancel subscribers candidate := by simp [cancel]

structure Scope where
  snapshot : Nat
  proofBody : Nat
  challenge : Nat
  target : Nat
  checker : Nat
  policy : Nat
  deriving DecidableEq

structure Receipt where
  scope : Scope
  obligation : Nat
  deriving DecidableEq

def covered (s : Scope) (needed : List Nat) (receipts : List Receipt) : Bool :=
  !needed.isEmpty && needed.all (fun n => receipts.contains ⟨s, n⟩)

theorem accepted_requires_each (s : Scope) (needed : List Nat) (rs : List Receipt)
    (ok : covered s needed rs = true) (n : Nat) (hn : n ∈ needed) :
    (⟨s, n⟩ : Receipt) ∈ rs := by
  simp only [covered, Bool.and_eq_true] at ok
  have hall := ok.2
  simpa using (List.all_eq_true.mp hall n hn)

theorem empty_scope_fails (s : Scope) (rs : List Receipt) : covered s [] rs = false := rfl

/-! A sequential replay of a topologically ordered action list. Compare the
actual worker return with the deterministic reference result before accepting
each step. A failed or missing step yields none. This describes a differential
checker. Ordinary production LakeFleet does not recompute the stock reference. -/
def replay {α β : Type} [DecidableEq β] (reference : α → β) :
    List (α × β) → Option (List β)
  | [] => some []
  | (desc, result) :: rest =>
    if result = reference desc then (replay reference rest).map (result :: ·) else none

theorem replay_refines {α β : Type} [DecidableEq β] (reference : α → β)
    (trace : List (α × β)) (results : List β) (ok : replay reference trace = some results) :
    results = trace.map (fun entry => reference entry.1) := by
  induction trace generalizing results with
  | nil => simpa [replay] using ok.symm
  | cons entry rest ih =>
    rcases entry with ⟨desc, result⟩
    by_cases h : result = reference desc
    · subst result
      cases hr : replay reference rest with
      | none => simp [replay, hr] at ok
      | some tail =>
        simp [replay, hr] at ok
        subst results
        simp [ih tail hr]
    · simp [replay, h] at ok

end LakeFleet
