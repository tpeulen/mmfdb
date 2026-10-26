"""The curation pipeline: evidence-led context and candidate packets.

Three small, generic pieces (no science lives here):

* :mod:`.scientific_context` -- immutable, versioned *briefing* entries that
  carry a curator's or a document's exact statement, its applicability, the
  inferences it prohibits, its accepted reading, its declared unresolved
  conflicts and its evidence references; plus the *acknowledgement receipts*
  that cite the exact briefing digest, the applicable entries and the claimed
  effect.  A receipt records a claim -- it never proves the behavior happened.
* :mod:`.adapter` -- the contract every project adapter implements: it turns
  raw inputs into observations and selected facts with field provenance and an
  explicit correction policy.
* :mod:`.candidate` / :mod:`.pipeline` -- the candidate execution packet
  (inputs, context, evidence and output hashes, applied constraints, unresolved
  fields, stage machine) and the one ``run()`` entry point the CLI and the
  Python API share.

The module never imports :mod:`mmfdb.deposit`; the deposit gates import this
package, never the other way round.
"""

from .scientific_context import (
    CONTEXT_SCHEMA,
    RECEIPT_SCHEMA,
    ContextError,
    ContextStore,
    acknowledge,
    canonical_json,
    entry_digest,
    validate_entry,
    validate_receipt,
)

__all__ = [
    "CONTEXT_SCHEMA",
    "RECEIPT_SCHEMA",
    "ContextError",
    "ContextStore",
    "acknowledge",
    "canonical_json",
    "entry_digest",
    "validate_entry",
    "validate_receipt",
]
