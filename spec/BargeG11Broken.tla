---- MODULE BargeG11Broken ----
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
    splitBrain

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
    splitBrain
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

DoWork ==
    /\ ~done
    /\ liveStep = ckptStep
    /\ liveStep < MaxStep
    /\ liveStep' = liveStep + 1
    /\ UNCHANGED <<
        activeEpoch, zombieEpochs, ckptEpoch, ckptStep,
        spent, reservedZombie, done, lostWork, failures,
        maxWrittenEpoch, splitBrain
       >>

WriteCkpt(e) ==
    /\ ~done
    /\ e = activeEpoch
    /\ ckptStep < liveStep
    /\ ckptEpoch' = e
    /\ ckptStep' = liveStep
    /\ maxWrittenEpoch' = IF e > maxWrittenEpoch THEN e ELSE maxWrittenEpoch
    /\ UNCHANGED <<
        activeEpoch, zombieEpochs, liveStep, spent,
        reservedZombie, done, lostWork, failures, splitBrain
       >>

\* Broken variant: removes the epoch fence on ZombieWriteAttempt so a stale
\* zombie epoch can overwrite checkpoints after failover.
ZombieWriteAttempt(e) ==
    /\ e \in zombieEpochs
    /\ e < activeEpoch
    /\ ckptEpoch' = e
    /\ ckptStep' = IF ckptStep < MaxStep THEN ckptStep + 1 ELSE ckptStep
    /\ splitBrain' = TRUE
    /\ UNCHANGED <<
        activeEpoch, zombieEpochs, liveStep, spent,
        reservedZombie, done, lostWork, failures, maxWrittenEpoch
       >>

ProviderFailCloseConfirmed(c) ==
    /\ ~done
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
          /\ UNCHANGED <<zombieEpochs, ckptEpoch, ckptStep, reservedZombie, maxWrittenEpoch, splitBrain>>

ProviderFailZombieUnconfirmed ==
    /\ ~done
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
          /\ UNCHANGED <<ckptEpoch, ckptStep, spent, maxWrittenEpoch, splitBrain>>

Complete(c) ==
    /\ ~done
    /\ c \in 1..NextEpochWorst
    /\ spent' = spent + c
    /\ done' = TRUE
    /\ UNCHANGED <<
        activeEpoch, zombieEpochs, ckptEpoch, ckptStep,
        liveStep, reservedZombie, lostWork, failures,
        maxWrittenEpoch, splitBrain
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

====
