import Std

namespace LakeFleet.Feedback

/-- Completion time summed over all independent jobs in a single nonpreemptive lane.
All jobs have already arrived. Each job completes one candidate. -/
def total : List Nat → Nat → Nat
  | [], _ => 0
  | cost :: tail, start => start + cost + total tail (start + cost)

/-- Placing a shorter job before a longer one cannot increase total feedback.
The two orders finish the pair at the same time, so the tail is unrestricted. -/
theorem shorter_first (a b start : Nat) (tail : List Nat) (h : a ≤ b) :
    total (a :: b :: tail) start ≤ total (b :: a :: tail) start := by
  simp only [total]
  rw [show start + a + b = start + b + a by omega]
  omega

/-- A fixed candidate releases reward only after both obligations have completed. -/
def reward (compiled checked : Bool) : Nat := if compiled && checked then 1 else 0

/-- Completing the second obligation has strictly higher marginal reward after
the first one completed. Candidate reward can violate diminishing returns. -/
theorem complementary :
    reward false true - reward false false < reward true true - reward true false := by decide

end LakeFleet.Feedback
