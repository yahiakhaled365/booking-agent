# Findings log (candidates for root-cause analyses, C11)
1. FAQ vector threshold 0.32 sits just above the highest unanswerable score (0.3163); recall@3 drops from 97% to 86% after thresholding. Tuned on only 5 unanswerable queries.
2. A patient with no saved preferences who asks what is saved gets "I don't have a tool to look up preferences" instead of "none saved" (prompt v3 wording).
3. Vector retrieval misses the plain address question. For "What is the address of the clinic?" the top results were emergency.md (0.509) and hours.md (0.486), and location.md was not in the top four. The file says "Find us at" and never says "address". The reply check from 13C exposed this because the scripted answer cited a file that was not retrieved.
