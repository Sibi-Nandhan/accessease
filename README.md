# AccessEase – voice-only hospital appointment assistant (demo)

Tap once. The app speaks, listens by itself, asks one question at a time
(problem → severity → govt/private → town → hospital → name → phone → date → time → confirm).
Tamil, English and Tanglish. All bookings are simulated.

## Run
    pip install -r requirements.txt
    cp .env.example .env      # add GEMINI_API_KEY and SARVAM_API_KEY
    python app.py             # open http://127.0.0.1:5000 in Chrome

Voice commands: "மெதுவாக" (slower), "மீண்டும்" (repeat).
Emergency words (Tamil/English) stop booking and say "call 108".
No microphone? Open "Helper mode" at the bottom and type what the person would say.
