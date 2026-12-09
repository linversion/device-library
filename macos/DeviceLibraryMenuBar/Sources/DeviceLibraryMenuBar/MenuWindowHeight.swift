import AppKit
import SwiftUI

/// Keep the panel anchored below the status item as rows grow or shrink.
struct MenuWindowHeight: NSViewRepresentable {
    let contentHeight: CGFloat

    func makeNSView(context: Context) -> HeightObserver {
        HeightObserver()
    }

    func updateNSView(_ view: HeightObserver, context: Context) {
        view.contentHeight = contentHeight
    }

    final class HeightObserver: NSView {
        var contentHeight: CGFloat = 0 {
            didSet {
                if oldValue != contentHeight { scheduleResize() }
            }
        }

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            scheduleResize()
        }

        private func scheduleResize() {
            // Apply the latest measurement after SwiftUI finishes its layout pass.
            DispatchQueue.main.async { [weak self] in
                guard let self, self.contentHeight > 0, let window = self.window else { return }
                let contentSize = NSSize(width: window.frame.width, height: self.contentHeight)
                let height = ceil(window.frameRect(forContentRect: NSRect(origin: .zero, size: contentSize)).height)
                var frame = window.frame
                guard abs(frame.height - height) >= 0.5 else { return }
                frame.origin.y = frame.maxY - height
                frame.size.height = height
                window.setFrame(frame, display: true)
            }
        }
    }
}
