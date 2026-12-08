---- MODULE BargeBroken ----
EXTENDS Naturals, FiniteSets

CONSTANTS Deployments

VARIABLES created, active, closed, owned, tag

vars == <<created, active, closed, owned, tag>>

Init ==
    /\ created = {}
    /\ active = {}
    /\ closed = {}
    /\ owned = {}
    /\ tag = [d \in Deployments |-> ""]

Create(d, run) ==
    /\ d \notin created
    /\ d \notin closed
    /\ created' = created \union {d}
    /\ active' = active \union {d}
    /\ closed' = closed
    /\ owned' = owned \union {d}
    /\ tag' = [tag EXCEPT ![d] = run]

Stutter ==
    UNCHANGED vars

Next ==
    \/ \E d \in Deployments, run \in {"r1", "r2"} : Create(d, run)
    \/ Stutter

Spec == Init /\ [][Next]_vars

NoForeignClose ==
    closed \subseteq created

NoOrphan ==
    created = active \union closed


EventuallyClosed ==
    <>([](created = closed))

PropFalse ==
    <>(closed = Deployments)

====
