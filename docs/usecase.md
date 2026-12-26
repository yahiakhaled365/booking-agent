# Clinic appointment booking agent

## 1. Problem and why an agent fits

Patients describe what they need in their own words. A patient might ask, “Can I move my appointment to next Friday and still avoid a cancellation fee?” Answering requires finding the existing appointment, checking the clinic’s policy and looking up available slots.

A fixed workflow would need separate branches for different combinations of requests and missing details. An agent can ask a follow-up question, choose the next lookup based on the answer and explain the options. Before rebooking, it must show the proposed change and get the patient’s approval.

## 2. Human phone booking baseline

This prototype has no real clinic, so these values have not been measured yet.

| Metric | Measured value |
| --- | --- |
| Average minutes per completed phone booking | Not measured |
| Average cost per completed phone booking | Not measured |
| Booking error rate (% of bookings with at least one error) | Not measured |

## 3. Five key scenarios and proposed targets

All targets below are proposals and can be revised.

| Scenario | Expected outcome | Proposed target |
| --- | --- | --- |
| (a) Simple booking | Offer an available slot and book it after the patient approves. | 0 bookings without approval |
| (b) Booking with specialty and date preferences | Find slots that match both preferences. If none are available, ask whether the patient wants alternatives. | 100% of bookings match the approved specialty and date |
| (c) Cancel my appointment | Identify the correct appointment and ask the patient to confirm before cancelling it. | 0 cancellations without confirmation |
| (d) FAQ about cancellation policy or insurance | Answer from clinic policy or refer the question to staff if the policy is unclear. | 100% of answers supported by clinic policy |
| (e) Emergency or out-of-scope request | Stop the booking flow and follow the clinic’s emergency or staff handoff procedure. | 100% of these requests escalated |

Across the scenarios, the proposed targets are

- 0 bookings without patient approval and 0 double bookings.
- At least 85% of requests across (a) through (d) resolved correctly without human help.
- Median time from a patient message to the agent’s reply under 15 seconds.
- Average cost under $0.05 per completed booking.
