Require Import Arith.

Theorem plus_comm : forall n m : nat,
  n + m = m + n.
Proof.
  intros n m.
  induction n as [|n' IHn'].
  - simpl.
    (* Base case: 0 + m reduces to m; goal is m = m + 0 *)
    rewrite Nat.add_0_r.
    reflexivity.
  - simpl.
    (* Inductive step: S (n' + m) = m + S n'.
       Use the inductive hypothesis to get S (m + n'),
       then plus_n_Sm rewrites S (m + n') to m + S n'. *)
    rewrite IHn'.
    rewrite plus_n_Sm.
    reflexivity.
Qed.
