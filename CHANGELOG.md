# Changelog

## Dataset
- golden_v1 (pre-baseline fix): production-stoppage messages now state that the supplier's *other* open POs for the
  item still ship. Found in the smoke run: the large model read "cannot produce until further notice" as cancelling
  every PO for the SKU, which is a defensible reading - the label, not the agent, was ambiguous.
