"use client";
// VisualBlock.jsx: renders ONE OpenUI visual (fee card, table, chart) inside a chat bubble.
//
// Architecture: MessageBubble splits a reply into text + visual source (splitReply),
// then hands the visual source here. This file is the safety layer between the
// model's raw OpenUI Lang and the page:
//   1. The OpenUI Renderer and our component library are loaded LAZILY with
//      next/dynamic, so they stay out of the first page load (saves ~60 kB).
//   2. An error boundary catches any render exception and shows nothing, so a bad
//      visual can never break the chat. The text above it is always still shown.
//   3. Invalid or partial Lang never throws: the Renderer just renders an empty
//      string, and the library renders nothing for unknown/over-cap props.
import { Component } from "react";
import dynamic from "next/dynamic";

// A tiny inner component that holds the heavy imports. It is the ONLY thing that
// imports the Renderer and the library, so splitting it out lets webpack put
// them in a separate chunk. ssr:false = load only in the browser, never on the server.
const LazyRenderer = dynamic(
  async () => {
    // Both modules load in parallel; they arrive together as one async chunk.
    const [{ Renderer }, { visualLibrary }] = await Promise.all([
      import("@openuidev/react-lang"),
      import("./library.jsx"),
    ]);
    // dynamic() expects the resolved value to be a React component.
    return function RendererWithLibrary({ source, isStreaming }) {
      return (
        <Renderer response={source} library={visualLibrary} isStreaming={isStreaming} />
      );
    };
  },
  { ssr: false, loading: () => null } // show nothing while the chunk downloads
);

// React error boundaries must be class components. If anything below throws
// while rendering, we swallow it and render nothing (null).
class VisualErrorBoundary extends Component {
  constructor(props) {
    super(props);
    this.state = { failed: false };
  }
  // Called by React when a descendant throws: flip into the "failed" state.
  static getDerivedStateFromError() {
    return { failed: true };
  }
  // Log for developers; users see nothing.
  componentDidCatch(error) {
    console.warn("Visual failed to render, showing text only:", error);
  }
  componentDidUpdate(prevProps) {
    // The source changed (e.g. more streamed text): give it another try.
    if (this.state.failed && prevProps.source !== this.props.source) {
      this.setState({ failed: false });
    }
  }
  render() {
    return this.state.failed ? null : this.props.children;
  }
}

/**
 * @param {{ source: string, isStreaming: boolean }} props
 *   source: the OpenUI Lang text after the `---visual---` line
 *   isStreaming: true while the reply is still arriving (partial blocks render progressively)
 */
export default function VisualBlock({ source, isStreaming }) {
  return (
    <VisualErrorBoundary source={source}>
      {/* .chat-visual gives spacing and keeps wide content inside the bubble */}
      <div className="chat-visual">
        <LazyRenderer source={source} isStreaming={isStreaming} />
      </div>
    </VisualErrorBoundary>
  );
}
