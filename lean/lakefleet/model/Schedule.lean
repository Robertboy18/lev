import Std

namespace LakeFleet.Schedule

abbrev Store := Nat → Nat

structure Action where
  output : Nat
  inputs : List Nat
  compute : List Nat → Nat

def write (s : Store) (key value : Nat) : Store := fun i => if i = key then value else s i

def execute (a : Action) (s : Store) : Store :=
  write s a.output (a.compute (a.inputs.map s))

def independent (a b : Action) : Prop :=
  a.output ≠ b.output ∧ a.output ∉ b.inputs ∧ b.output ∉ a.inputs

theorem other_inputs (a : Action) (s : Store) (inputs : List Nat) (h : a.output ∉ inputs) :
    inputs.map (execute a s) = inputs.map s := by
  apply List.map_congr_left
  intro i hi
  have hn : i ≠ a.output := fun eq => h (eq ▸ hi)
  simp [execute, write, hn]

theorem swap_independent (a b : Action) (s : Store) (h : independent a b) :
    execute b (execute a s) = execute a (execute b s) := by
  obtain ⟨different, h₁, h₂⟩ := h
  have hb := other_inputs a s b.inputs h₁
  have ha := other_inputs b s a.inputs h₂
  unfold execute at hb ha ⊢
  rw [hb, ha]
  funext i
  by_cases isA : i = a.output
  · subst i
    simp [write, different]
  · by_cases isB : i = b.output <;> simp [write, isA, isB, Ne.symm different]

def run : List Action → Store → Store
  | [], s => s
  | a :: rest, s => run rest (execute a s)

inductive Reorder : List Action → List Action → Prop where
  | same (xs) : Reorder xs xs
  | prepend (a : Action) {xs ys} : Reorder xs ys → Reorder (a :: xs) (a :: ys)
  | swap (a b : Action) (tail) : independent a b → Reorder (a :: b :: tail) (b :: a :: tail)
  | trans {xs ys zs} : Reorder xs ys → Reorder ys zs → Reorder xs zs

theorem schedule_refines {xs ys : List Action} (equiv : Reorder xs ys) (s : Store) :
    run xs s = run ys s := by
  induction equiv generalizing s with
  | same => rfl
  | prepend a _ ih => exact ih (execute a s)
  | swap a b tail h => simp only [run, swap_independent a b s h]
  | trans _ _ ih₁ ih₂ => exact (ih₁ s).trans (ih₂ s)

/-- On a fixed schedule, shortening every path through a barrier by `released` ticks
can save only the lead that the longest such path has over the longest bypass.
Path lengths and releases are nonnegative integer ticks. -/
theorem barrier_makespan_gain (through bypass released : Nat) :
    max through bypass - max (through - released) bypass = min released (through - bypass) := by
  omega

end LakeFleet.Schedule
