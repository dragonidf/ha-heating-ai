# Prefer-night: substitute useful storage for next-day rescue

1. Reproduce the limitation in tests/test_night_substitution.py. Exercise the real
   thermal replay with an unavoidable pre-night shortfall and conditional
   next-day rescue beyond the public horizon. Require actual rescue reduction
   without exceeding the upper trajectory or increasing shortfall anywhere.
2. In heating_stability.py, try a bounded set of paired changes (extend available
   night heat, remove projected daytime heat) within existing search limits.
   Compare the full calculation period, not only the 24 h display. Preserve
   earlier commitments, later nights, the morning minimum, budget, outages,
   holds, strict coast checks and live execution guards. Keep the incumbent
   if no improvement passes. No changes to the other strategies.
3. Invalidate only old prefer-night references, keep harmless replays stable,
   and use the same non-worsening comparison for equal-deficit results.
4. Regenerate release metadata and run make check test, independent scenarios,
   native/browser checks, and timed baseline/candidate comparisons. Check the
   Marketplace ZIP. Nothing in this plan grants permission to install/restart.
