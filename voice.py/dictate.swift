import Foundation
import Speech
import AVFoundation

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(1)
}

guard CommandLine.arguments.count == 2 else { fail("A recording is required.") }
let url = URL(fileURLWithPath: CommandLine.arguments[1])
var recognizer: SFSpeechRecognizer?
var task: SFSpeechRecognitionTask?
var attempt = 0

func reportError(_ error: Error) -> Never {
    let e = error as NSError
    if e.code == 1110 {
        fail("No speech was recognized. Record again closer to the microphone. (\(e.domain) \(e.code))")
    }
    fail("Mac on-device speech recognition failed. Check Speech Recognition permissions and the English language model. (\(e.domain) \(e.code))")
}

func recognize(useBuffer: Bool) {
    guard let recognizer = recognizer else { fail("Speech recognizer is unavailable.") }
    attempt += 1
    let currentAttempt = attempt
    let request: SFSpeechRecognitionRequest
    var bufferRequest: SFSpeechAudioBufferRecognitionRequest?
    var audioFile: AVAudioFile?
    if useBuffer {
        do {
            audioFile = try AVAudioFile(forReading: url)
        } catch {
            fail("The recording could not be read. Please record again.")
        }
        let buffered = SFSpeechAudioBufferRecognitionRequest()
        bufferRequest = buffered
        request = buffered
    } else {
        request = SFSpeechURLRecognitionRequest(url: url)
    }
    request.requiresOnDeviceRecognition = true
    request.shouldReportPartialResults = false
    task = recognizer.recognitionTask(with: request) { result, error in
        DispatchQueue.main.async {
            guard currentAttempt == attempt else { return }
            if let result = result, result.isFinal {
                print(result.bestTranscription.formattedString)
                exit(0)
            }
            if let error = error {
                if useBuffer && (error as NSError).code != 1110 {
                    recognize(useBuffer: false)
                } else {
                    reportError(error)
                }
            }
        }
    }
    if let buffered = bufferRequest, let file = audioFile {
        let format = file.processingFormat
        guard let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 4096) else {
            fail("The recording could not be processed.")
        }
        do {
            while file.framePosition < file.length {
                try file.read(into: buffer, frameCount: 4096)
                if buffer.frameLength == 0 { break }
                buffered.append(buffer)
            }
            buffered.endAudio()
        } catch {
            buffered.endAudio()
            fail("The recording could not be read. Please record again.")
        }
    }
}

SFSpeechRecognizer.requestAuthorization { status in
    DispatchQueue.main.async {
        guard status == .authorized else {
            fail("Speech recognition permission was denied. Allow Scarlet Dictation or the app running Streamlit in macOS Privacy & Security.")
        }
        recognizer = SFSpeechRecognizer(locale: Locale(identifier: "en-US"))
        guard let speech = recognizer, speech.isAvailable, speech.supportsOnDeviceRecognition else {
            fail("On-device English speech recognition is unavailable on this Mac.")
        }
        recognize(useBuffer: true)
    }
}
DispatchQueue.main.asyncAfter(deadline: .now() + 75) {
    fail("Speech recognition timed out. Please try a shorter recording.")
}
RunLoop.main.run()
