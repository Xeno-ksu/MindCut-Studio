# Optional original sample

`original-sample.mp4` is an original 25.4-second synthetic spoken passage generated for this project's validation. It contains no downloaded recording. `original-script.txt` is its source text. `word-timings.json` is the actual 80-word faster-whisper result, including its ordinary recognition imperfections; it is not fabricated ground-truth alignment.

The normal workflow starts by dropping a YouTube link into Studio. This sample is an optional way to check the local editor while setting up your model or source connection:

1. Choose **Local video** and select `original-sample.mp4`.
2. Enable **manual mode** in Project options. For a quick test without loading a speech model, also attach `word-timings.json` as the optional timed transcript.
3. Create the project, select actual transcript words, and add a clip.
4. Set the hook and copy, preview it, and render the final MP4.

To exercise genuine speech recognition, omit the transcript attachment. Manual mode skips the editorial model but still performs real local transcription. The example is not imported into your project history automatically, and it is never published without your scheduling or autopilot authorization.
