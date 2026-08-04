from dotenv import load_dotenv

load_dotenv()
from utils.audio_processor import process_input
from core.transcriber import transcribe_all
from core.summarizer import summarize,generate_title
from core.extractor import extract_action_items,extract_key_decisions,extract_questions


source="https://youtu.be/zYGDpG-pTho?si=cZgDR843lXAq5H2Z"
language="english"

chunks, temp_dir = process_input(source)
try:
    transcript=transcribe_all(chunks,language=language)
    print("Transcript\n")
    print(transcript[:500]+"..." if len(transcript)>500 else transcript)
finally:
    from utils.audio_processor import cleanup_temp_dir
    cleanup_temp_dir(temp_dir)

title=generate_title(transcript)
summary=summarize(transcript)

print(f"TITLE :{title}")
print("\n SUMMARY")
print(summary)

