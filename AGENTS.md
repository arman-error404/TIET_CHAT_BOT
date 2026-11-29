# About Project
Scout is an AI agent which the college is building to answer admission related queries.
It has chat, browser voice and Twilio calls.

Our main product is making a voice agent that is fast, accurate and give right answers to users. 

For conversation part we are using OpenAI's GPT-6 Luna in Fast Mode.
For Page Index lookups we are using OpenAI's GPT-6 Luna by default. but we also have options to use Jev by typesafe or OpenAI's Decision API. (we are using gpt 6 luna because it can traverse mulitple steps and branches in single call unlike the decision models which go step by step even if they are faster for single call)

for Speech-to-text we are using saaras:v3-realtime
for Text-to-speech we are using bulbul:v3

we are using streaming for all services to reduce latency and improve user experience.

For Speech Interruption we are using Jev by Typesafe because it is fast. When the user speaks whle Scout is speaking, we are immediately stopping Scout's speech we first send the user's speech to Jev to classify if it an interruption or acknowledgment then stop or continue Scout's speech accordingly. We are controlling this behaviour using env variables. But out direction is this.


## College Data
The PageIndex is built from PDFs in `PDFS/` and stored as local JSON under `pageindex_data/`.
`index_with_openrouter.py` creates or updates this local index; pass `--fresh` to rebuild existing documents. The index is used by Scout to answer questions about the college.
`index_docs.py` script uses the PageIndex cloud service
At runtime, the backend loads the local JSON trees into a document store.
The ai agent receives a compact catalog of document and section outlines with IDs for navigation not the full index.
AI agent selects source IDs, and the application reads the matching source text locally. (we prevent it from accessing the same source ids multiple times)
The model receives that text as evidence with document, section, page, source ID, and text fields.


## Git workflow
- Never commit or push repository changes directly to `main`.
- Start each change on a separate branch based on the current `main`, make sure branch doesnt start with codex/ as prefix.
- Create small, focused commits as work progresses.
- When subagents are available, delegate commit creation to a low-cost model when practical, and let it work asynchronously in the background.
- Push the branch and create a pull request for every repository change.
- when work is done , check if the facts mentioned in AGENTS.md are still valid if not don't update them youself. Tell the human to make the changes.


## General Rules
- Before changing code that uses Sarvam’s API or SDK, consult the latest official Sarvam documentation for the affected feature.
- If user is even slightly wrong or off the track about something let if know clearly the truth of what the code is actaully doing. 
- Run tests only when necessary and only run relevent tests. 
- Make sure latency is minimal for the AI Agent. If you are making changes that will increase latency, make sure to discuss it with the human. 