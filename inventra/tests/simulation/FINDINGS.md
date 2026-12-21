# Household simulation findings

## Fixed bugs

- FIXED Voice retries with different commands. The consume-by-name service checks the payload and returns HTTP 409 with OPERATION_ID_PAYLOAD_MISMATCH.
- FIXED Oversized stock corrections. Correction quantity validation rejects values beyond the SQLite integer range with HTTP 422 and VALIDATION_ERROR.

## Known limitations

- Migration 0013 preserves a referenced deleted location as UPDATE with deletedAt, even when the referencing batch has zero stock.
- Downgrade restores a missing frozen date only for a matching purchase at the same location. A moved batch can retain NULL.
- A round trip through 0012 preserves the tested legacy columns but loses WP45 adjustment events, event batch links, purchase freeze and date fields, thaw markers and date kinds. Bought-frozen stock becomes FROZEN_UNKNOWN.
- A legacy FRESH batch can retain stored_at. Only FROZEN_BY_ME uses that value as a freeze date.
- Voice matching strips common suffixes, so the stem Tomat can match Frische Tomaten.
