"""NF-26 Privacy center: what IRIS knows (inventory), what left this machine (egress ledger), when the mic
woke (mic log), and the owner's levers (forget, export, wipe).

Everything here is owner data on this machine. Nothing in this package makes a network call. The ledger and the
mic log hold metadata only (domain, byte count, tool, time; wake time, device, transcript length): never URLs
with paths or queries, never transcripts, never audio.
"""
