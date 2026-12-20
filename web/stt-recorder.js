// Copy microphone samples on the audio thread; never filter or normalize them.
class STTPCMCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.buffer = new Float32Array(2048);
    this.used = 0;
    this.active = true;
    this.port.onmessage = ({ data }) => {
      if (data.type === 'stop') {
        this.active = false;
        this.flush();
        this.port.postMessage({ type: 'stopped' });
      }
    };
  }
  flush() {
    if (!this.used) return;
    const chunk = this.buffer.slice(0, this.used);
    this.port.postMessage({ type: 'chunk', samples: chunk }, [chunk.buffer]);
    this.used = 0;
  }
  process(inputs) {
    const input = inputs[0]?.[0];
    if (!this.active || !input) return true;
    for (let i = 0; i < input.length; i++) {
      this.buffer[this.used++] = input[i];
      if (this.used === this.buffer.length) this.flush();
    }
    return true;
  }
}
registerProcessor('stt-pcm-capture', STTPCMCapture);
