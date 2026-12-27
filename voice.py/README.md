# Scarlet voice

Dictation uses Faster Whisper with the local English tiny.en model in
models/tiny.en. Recordings are transcribed on the Streamlit host. Browser
microphone permission is required. macOS Speech Recognition permission is
not used by this transcription path.

Start Streamlit with the project virtual environment. The first recording
loads the model and may take a moment. Review the transcript before sending.

If moving the project, install requirements.txt in the project environment
and obtain Systran/faster-whisper-tiny.en from Hugging Face into
models/tiny.en. The app loads only the local model.
