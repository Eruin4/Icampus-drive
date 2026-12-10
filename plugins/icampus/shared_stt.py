"""Low-priority, chunked lecture transcription through the shared GPU service."""
import importlib.util
from pathlib import Path

class SharedGPUSTT:
    def __init__(self,language,segment_type,error_type):
        self.language=language
        self.segment_type=segment_type
        self.error_type=error_type

    def transcribe(self,audio_path,*,language=None):
        try:
            path=Path('/home/eruin/project/voice-gpu/client.py')
            spec=importlib.util.spec_from_file_location('voice_gpu_client',path)
            client=importlib.util.module_from_spec(spec)
            spec.loader.exec_module(client)
            result=client.transcribe_file(audio_path,language=language or self.language,priority=10)
            return [self.segment_type(s['start'],s['text']) for s in result['segments']]
        except Exception:
            raise self.error_type('shared-stt-failed') from None
