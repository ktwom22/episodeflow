from transcribe import transcribe_audio
from formatter import generate_assets

def main():
    print("1. Transcribing audio locally...")
    transcript = transcribe_audio("sample.mp3", model_size="base")

    with open("style_samples.txt", "r", encoding="utf-8") as f:
        style_samples = f.read()

    print("2. Generating newsletter and chapters...")
    result = generate_assets(transcript, style_samples)

    with open("output_newsletter.md", "w", encoding="utf-8") as f:
        f.write(f"# {result.subject_line}\n\n")
        f.write(result.newsletter_markdown + "\n\n")
        f.write("## YouTube Chapters\n")
        for ch in result.youtube_chapters:
            f.write(f"- {ch.timestamp} {ch.title}\n")
        f.write("\n## Social Pull-Quotes\n")
        for quote in result.social_quotes:
            f.write(f"> \"{quote}\"\n\n")

    print("Done! Open output_newsletter.md to inspect the result.")

if __name__ == "__main__":
    main()