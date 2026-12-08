---- MODULE Barge ----
EXTENDS Naturals, FiniteSets

CONSTANTS Deployments, Providers, MaxSteps

VARIABLES owned, active, closed, tag, steps

vars == <<owned, active, closed, tag, steps>>

Init ==
    /\ owned = {}
    /\ active = {}
    /\ closed = {}
    /\ tag = [d \in Deployments |-> ""]
    /\ steps = 0

Create(d, run) ==
    /\ d \notin active \union closed
    /\ tag[d] = run
    /\ active' = active \union {d}
    /\ owned' = owned \union {d}
    /\ closed' = closed
    /\ steps' = steps + 1

Crash ==
    /\ active' = active
    /\ owned' = owned
    /\ closed' = closed
    /\ tag' = tag
    /\ steps' = steps + 1

Reconcile(d) ==
    /\ d \in active
    /\ tag[d] # ""
    /\ d \notin owned
    /\ active' = active \ {d}
    /\ closed' = closed \union {d}
    /\ owned' = owned
    /\ tag' = tag
    /\ steps' = steps + 1

RuntimeLimit(d) ==
    /\ d \in active
    /\ steps >= MaxSteps
    /\ active' = active \ {d}
    /\ closed' = closed \union {d}
    /\ owned' = owned
    /\ tag' = tag
    /\ steps' = steps + 1

Next ==
    \/ \E d \in Deployments, run \in {"r1", "r2"} : Create(d, run)
    \/ Crash
    \/ \E d \in Deployments : Reconcile(d)
    \/ \E d \in Deployments : RuntimeLimit(d)

Spec == Init /\ [][Next]_vars /\ WF_vars(Next)

NoForeignClose ==
    \A d \in closed : tag[d] # ""

NoOrphan ==
    \A d \in Deployments : tag[d] # "" => d \in active \union closed

EventuallyClosed ==
    \A d \in Deployments : tag[d] # "" => <>(d \in closed)

====
