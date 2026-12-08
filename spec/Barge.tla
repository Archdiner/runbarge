---- MODULE Barge ----
EXTENDS Naturals, FiniteSets

CONSTANTS Deployments, MaxSteps

VARIABLES created, active, closed, owned, tag, steps

vars == <<created, active, closed, owned, tag, steps>>

Init ==
    /\ created = {}
    /\ active = {}
    /\ closed = {}
    /\ owned = {}
    /\ tag = [d \in Deployments |-> ""]
    /\ steps = 0

Create(d, run) ==
    /\ d \notin created
    /\ d \notin closed
    /\ created' = created \union {d}
    /\ active' = active \union {d}
    /\ closed' = closed
    /\ owned' = owned \union {d}
    /\ tag' = [tag EXCEPT ![d] = run]
    /\ steps' = steps + 1

LoseRecord(d) ==
    /\ d \in active
    /\ d \in owned
    /\ owned' = owned \ {d}
    /\ created' = created
    /\ active' = active
    /\ closed' = closed
    /\ tag' = tag
    /\ steps' = steps + 1

Reconcile(d) ==
    /\ d \in active
    /\ tag[d] # ""
    /\ d \notin owned
    /\ active' = active \ {d}
    /\ closed' = closed \union {d}
    /\ created' = created
    /\ owned' = owned
    /\ tag' = tag
    /\ steps' = steps + 1

RuntimeLimit(d) ==
    /\ d \in active
    /\ steps >= MaxSteps
    /\ active' = active \ {d}
    /\ closed' = closed \union {d}
    /\ created' = created
    /\ owned' = owned
    /\ tag' = tag
    /\ steps' = steps + 1

RuntimeLimitAction ==
    \E d \in Deployments : RuntimeLimit(d)

Tick ==
    /\ steps < MaxSteps
    /\ steps' = steps + 1
    /\ UNCHANGED <<created, active, closed, owned, tag>>

Done ==
    UNCHANGED vars

Next ==
    \/ Done
    \/ \E d \in Deployments, run \in {"r1", "r2"} : Create(d, run)
    \/ \E d \in Deployments : LoseRecord(d)
    \/ \E d \in Deployments : Reconcile(d)
    \/ RuntimeLimitAction
    \/ Tick

Spec == Init /\ [][Next]_vars /\ WF_vars(Tick) /\ WF_vars(RuntimeLimitAction)

NoForeignClose ==
    closed \subseteq created

NoOrphan ==
    created = active \union closed

EventuallyClosed ==
    <>([](created = closed))

====
