/* 录音用 AudioWorklet：把麦克风数据按 4096 帧一块发回主线程，重采样交给主线程。 */

class RecorderProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.on = false;
    this.size = 4096;
    this.buf = new Float32Array(this.size);
    this.filled = 0;
    this.port.onmessage = (e) => {
      this.on = Boolean(e.data && e.data.on);
    };
  }

  process(inputs) {
    const input = inputs[0] && inputs[0][0];
    if (!this.on || !input) return true;
    for (let i = 0; i < input.length; i += 1) {
      this.buf[this.filled] = input[i];
      this.filled += 1;
      if (this.filled === this.size) {
        this.port.postMessage(this.buf.slice(0)); // 复制一份，别让下一轮覆盖
        this.filled = 0;
      }
    }
    return true;
  }
}

registerProcessor('homeos-recorder', RecorderProcessor);
