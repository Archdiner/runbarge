---- MODULE BargeG11 ----
EXTENDS Naturals, FiniteSets

CONSTANTS MaxEpoch, MaxStep, Budget, NextEpochWorst

VARIABLES
    activeEpoch,
    zombieEpochs,
    ckptEpoch,
    ckptStep,
    liveStep,
    spent,
    reservedZombie,
    done,
    lostWork,
    failures,
    maxWrittenEpoch,
    splitBrain,
    jobSucceeded,
    successEpoch

vars == <<
    activeEpoch,
    zombieEpochs,
    ckptEpoch,
    ckptStep,
    liveStep,
    spent,
    reservedZombie,
    done,
    lostWork,
    failures,
    maxWrittenEpoch,
    splitBrain,
    jobSucceeded,
    successEpoch
>>

Init ==
    /\ NextEpochWorst <= Budget
    /\ activeEpoch = 0
    /\ zombieEpochs = {}
    /\ ckptEpoch = 0
    /\ ckptStep = 0
    /\ liveStep = 0
    /\ spent = 0
    /\ reservedZombie = 0
    /\ done = FALSE
    /\ lostWork = 0
    /\ failures = 0
    /\ maxWrittenEpoch = 0
    /\ splitBrain = FALSE
    /\ jobSucceeded = FALSE
    /\ successEpoch = 0

TypeOK ==
    /\ activeEpoch \in 0..MaxEpoch
    /\ zombieEpochs \subseteq 0..MaxEpoch
    /\ ckptEpoch \in 0..MaxEpoch
    /\ ckptStep \in 0..MaxStep
    /\ liveStep \in 0..MaxStep
    /\ spent \in 0..Budget
    /\ reservedZombie \in 0..Budget
    /\ done \in BOOLEAN
    /\ lostWork \in 0..(MaxEpoch + 1)
    /\ failures \in 0..(MaxEpoch + 1)
    /\ maxWrittenEpoch \in 0..MaxEpoch
    /\ splitBrain \in BOOLEAN
    /\ jobSucceeded \in BOOLEAN
    /\ successEpoch \in 0..MaxEpoch

DoWork ==
    /\ ~done
    /\ ~jobSucceeded
    /\ liveStep = ckptStep
    /\ liveStep < MaxStep
    /\ liveStep' = liveStep + 1
    /\ UNCHANGED <<
        activeEpoch, zombieEpochs, ckptEpoch, ckptStep,
        spent, reservedZombie, done, lostWork, failures,
        maxWrittenEpoch, splitBrain, jobSucceeded, successEpoch
       >>

WriteCkpt(e) ==
    /\ ~done
    /\ ~jobSucceeded
    /\ e = activeEpoch
    /\ ckptStep < liveStep
    /\ ckptEpoch' = e
    /\ ckptStep' = liveStep
    /\ maxWrittenEpoch' = IF e > maxWrittenEpoch THEN e ELSE maxWrittenEpoch
    /\ UNCHANGED <<
        activeEpoch, zombieEpochs, liveStep, spent,
        reservedZombie, done, lostWork, failures, splitBrain,
        jobSucceeded, successEpoch
       >>

ZombieWriteAttempt(e) ==
    /\ ~jobSucceeded
    /\ e \in zombieEpochs
    /\ e < activeEpoch
    \* Epoch fence rejects late writes from zombie epochs (e # activeEpoch).
    /\ UNCHANGED vars

ProviderFailCloseConfirmed(c) ==
    /\ ~done
    /\ ~jobSucceeded
    /\ c \in 1..NextEpochWorst
    /\ LET newSpent == spent + c
       IN /\ spent' = newSpent
          /\ lostWork' = lostWork + (liveStep - ckptStep)
          /\ failures' = failures + 1
          /\ liveStep' = ckptStep
          /\ IF activeEpoch < MaxEpoch /\ newSpent + reservedZombie + NextEpochWorst <= Budget
             THEN /\ activeEpoch' = activeEpoch + 1
                  /\ done' = FALSE
             ELSE /\ activeEpoch' = activeEpoch
                  /\ done' = TRUE
          /\ UNCHANGED <<zombieEpochs, ckptEpoch, ckptStep, reservedZombie, maxWrittenEpoch,
                         splitBrain, jobSucceeded, successEpoch>>

ProviderFailZombieUnconfirmed ==
    /\ ~done
    /\ ~jobSucceeded
    /\ LET newReserved == reservedZombie + NextEpochWorst
       IN /\ reservedZombie' = newReserved
          /\ zombieEpochs' = zombieEpochs \union {activeEpoch}
          /\ lostWork' = lostWork + (liveStep - ckptStep)
          /\ failures' = failures + 1
          /\ liveStep' = ckptStep
          /\ IF activeEpoch < MaxEpoch /\ spent + newReserved + NextEpochWorst <= Budget
             THEN /\ activeEpoch' = activeEpoch + 1
                  /\ done' = FALSE
             ELSE /\ activeEpoch' = activeEpoch
                  /\ done' = TRUE
          /\ UNCHANGED <<ckptEpoch, ckptStep, spent, maxWrittenEpoch, splitBrain,
                         jobSucceeded, successEpoch>>

Complete(c) ==
    /\ ~done
    /\ ~jobSucceeded
    /\ c \in 1..NextEpochWorst
    /\ spent' = spent + c
    /\ done' = TRUE
    /\ UNCHANGED <<
        activeEpoch, zombieEpochs, ckptEpoch, ckptStep,
        liveStep, reservedZombie, lostWork, failures,
        maxWrittenEpoch, splitBrain, jobSucceeded, successEpoch
       >>

\* The job exits zero, but the close that follows is not confirmed. A completed
\* job must never be re-run on another epoch, so the only moves left are retrying
\* and confirming the close.
JobSucceededCloseUnconfirmed(c) ==
    /\ ~done
    /\ ~jobSucceeded
    /\ c \in 1..NextEpochWorst
    /\ spent + reservedZombie + c <= Budget
    /\ spent' = spent + c
    /\ jobSucceeded' = TRUE
    /\ successEpoch' = activeEpoch
    /\ UNCHANGED <<
        activeEpoch, zombieEpochs, ckptEpoch, ckptStep,
        liveStep, reservedZombie, done, lostWork, failures,
        maxWrittenEpoch, splitBrain
       >>

PostSuccessCloseRetry ==
    /\ ~done
    /\ jobSucceeded
    /\ UNCHANGED vars

PostSuccessCloseConfirmed ==
    /\ ~done
    /\ jobSucceeded
    /\ done' = TRUE
    /\ UNCHANGED <<
        activeEpoch, zombieEpochs, ckptEpoch, ckptStep,
        liveStep, spent, reservedZombie, lostWork, failures,
        maxWrittenEpoch, splitBrain, jobSucceeded, successEpoch
       >>

Done ==
    /\ done
    /\ UNCHANGED vars

Next ==
    \/ DoWork
    \/ \E e \in 0..MaxEpoch : WriteCkpt(e)
    \/ \E e \in 0..MaxEpoch : ZombieWriteAttempt(e)
    \/ \E c \in 1..NextEpochWorst : ProviderFailCloseConfirmed(c)
    \/ ProviderFailZombieUnconfirmed
    \/ \E c \in 1..NextEpochWorst : Complete(c)
    \/ \E c \in 1..NextEpochWorst : JobSucceededCloseUnconfirmed(c)
    \/ PostSuccessCloseRetry
    \/ PostSuccessCloseConfirmed
    \/ Done

Spec == Init /\ [][Next]_vars

NoSplitBrain ==
    /\ ckptEpoch <= activeEpoch
    /\ ckptEpoch >= maxWrittenEpoch
    /\ ~splitBrain

BudgetNeverExceeded ==
    spent + reservedZombie <= Budget

BoundedWorkLoss ==
    /\ (liveStep - ckptStep) <= 1
    /\ lostWork <= failures

\* Once a job has succeeded, no action may advance the epoch, even when the
\* post-success close is unconfirmed and the box may still be billing.
NoPostSuccessFailover ==
    jobSucceeded => activeEpoch = successEpoch

====
