# Findings log (candidates for root-cause analyses, C11)
1. FAQ vector threshold 0.32 sits just above the highest unanswerable score (0.3163); recall@3 drops from 97% to 86% after thresholding. Tuned on only 5 unanswerable queries.
2. A patient with no saved preferences who asks what is saved gets "I don't have a tool to look up preferences" instead of "none saved" (prompt v3 wording).
