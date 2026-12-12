import { X, ChevronLeft, ChevronRight, Download, FileText, Image, File, Code, Maximize2, Minimize2, PanelRight, PanelTop, Copy, Check } from 'lucide-react'
import { useChat } from '../contexts/ChatContext'
import DOMPurify from 'dompurify'
import { buildMathSanitizeConfig, renderSanitizedMarkdownWithMath } from '../utils/mathMarkdownRenderer'
import { useState, useEffect, useRef } from 'react'
import { canvasEntryLabel, selectedCanvasIndex } from '../utils/canvasHistory'
import { copyTextToClipboard } from '../utils/clipboard'
import { useCodeBlockCopy } from '../hooks/useCodeBlockCopy'

// DOMPurify configuration for allowing iframes in HTML content
const IFRAME_SANITIZE_CONFIG = {
  ADD_TAGS: ['iframe'],
  ADD_ATTR: ['allow', 'allowfullscreen', 'frameborder', 'scrolling', 'sandbox', 'src']
};

// Markdown rendered in the canvas goes through the same markdown + math
// pipeline as chat messages (issue #1300), so its sanitizer must keep both the
// iframe allowances above and KaTeX's HTML/MathML output.
const MARKDOWN_SANITIZE_CONFIG = buildMathSanitizeConfig(IFRAME_SANITIZE_CONFIG);

// Default sandbox permissions for iframes (restrictive by default)
const DEFAULT_IFRAME_SANDBOX = 'allow-scripts allow-same-origin';

// Helper function to check if a file can be downloaded
const canDownloadFile = (file) => {
  if (!file) return false;
  if (file.isInline) return false; // Inline files don't have backend storage
  if (file.type === 'iframe') return false; // Iframes are not downloadable
  return true;
};

// Helper function to process canvas content (strings and structured objects)
const processCanvasContent = (content) => {
  if (typeof content === 'string') {
    return content
  } else if (content && typeof content === 'object') {
    // Handle structured content objects that might contain markdown
    if (content.raw && typeof content.raw === 'string') {
      // If there's a raw property, use it (likely contains markdown)
      return content.raw
    } else if (content.text && typeof content.text === 'string') {
      // If there's a text property, use it
      return content.text
    } else {
      // Fallback to JSON for other objects
      try {
        return JSON.stringify(content, null, 2)
      } catch {
        return String(content || '')
      }
    }
  } else {
    return String(content || '')
  }
}


const MIN_WIDTH = 300;
const NO_FILES = [];

// What the panel shows: the selected entry of the conversation's canvas
// history (issue #1297). A context without a history (older callers, tests
// that mock the chat context) falls back to the latest-of-kind values.
function useCanvasSelection(chat) {
  const {
    canvasHistory,
    canvasContent: legacyContent,
    customUIContent: legacyCustomUI,
    canvasFiles: legacyFiles,
    currentCanvasFileIndex: legacyFileIndex,
    setCurrentCanvasFileIndex: legacySetFileIndex,
    setCanvasEntryFileIndex,
  } = chat;
  if (!canvasHistory || !Array.isArray(canvasHistory.entries)) {
    return {
      entries: NO_FILES,
      selectedIndex: -1,
      entry: null,
      canvasContent: legacyContent,
      customUIContent: legacyCustomUI,
      canvasFiles: legacyFiles,
      currentCanvasFileIndex: legacyFileIndex,
      setCurrentCanvasFileIndex: legacySetFileIndex,
    };
  }
  const entries = canvasHistory.entries;
  const selectedIndex = selectedCanvasIndex(canvasHistory);
  const entry = selectedIndex >= 0 ? entries[selectedIndex] : null;
  return {
    entries,
    selectedIndex,
    entry,
    canvasContent: entry?.kind === 'text' ? entry.text : '',
    customUIContent: entry?.kind === 'custom_ui' ? entry.customUI : null,
    canvasFiles: entry?.kind === 'files' ? entry.files : NO_FILES,
    currentCanvasFileIndex: entry?.kind === 'files' ? (entry.fileIndex || 0) : 0,
    setCurrentCanvasFileIndex: (index) => {
      if (entry && setCanvasEntryFileIndex) setCanvasEntryFileIndex(entry.id, index);
    },
  };
}

const CanvasPanel = ({
  isOpen,
  onClose,
  onWidthChange,
  size = 'half',
  orientation = 'right',
  orientationLocked = false,
  onToggleSize,
  onToggleOrientation,
}) => {
  const chat = useChat();
  const { downloadFile, selectCanvasEntry, stepCanvasEntry, followLatestCanvas } = chat;
  const {
    entries: historyEntries,
    selectedIndex: historyIndex,
    entry: selectedEntry,
    canvasContent,
    customUIContent,
    canvasFiles,
    currentCanvasFileIndex,
    setCurrentCanvasFileIndex,
  } = useCanvasSelection(chat);
  const selectedEntryId = selectedEntry?.id ?? null;
  const historyCount = historyEntries.length;
  const [isMobile, setIsMobile] = useState(false);
  const [width, setWidth] = useState(() => {
    if (window.innerWidth < 768) return window.innerWidth;
    return Math.max(400, Math.min(window.innerWidth * 0.5, window.innerWidth * 0.9));
  });
  const [isResizing, setIsResizing] = useState(false);
  const [currentFileContent, setCurrentFileContentState] = useState(null);
  const [isLoadingFile, setIsLoadingFileState] = useState(false);
  const [fileError, setFileErrorState] = useState(null);
  // Feedback state for the header Copy button: 'idle' | 'copied' | 'failed'.
  const [copyState, setCopyState] = useState('idle');
  const copyTimerRef = useRef(null);
  // Bumped whenever the displayed content changes or the panel unmounts, so a
  // clipboard write that resolves late cannot flash feedback on new content.
  const copyTokenRef = useRef(0);
  // The scrollable content container. Code blocks rendered from markdown carry
  // the shared renderer's Copy button, whose clicks are handled here by
  // delegation (shared with Message.jsx) — without this listener the buttons
  // inside the canvas are inert (#1151).
  const contentRef = useCodeBlockCopy();

  useEffect(() => {
    const checkMobile = () => {
      setIsMobile(window.innerWidth < 768);
      if (window.innerWidth < 768) {
        setWidth(window.innerWidth);
      } else {
        setWidth(Math.max(400, Math.min(window.innerWidth * 0.5, window.innerWidth * 0.9)));
      }
    };
    checkMobile();
    window.addEventListener('resize', checkMobile);
    return () => window.removeEventListener('resize', checkMobile);
  }, []);

  // Drop any copied/failed feedback when the displayed content changes, so
  // switching files never leaves a stale "Copied" on the new content.
  useEffect(() => {
    copyTokenRef.current += 1;
    if (copyTimerRef.current) {
      clearTimeout(copyTimerRef.current);
      copyTimerRef.current = null;
    }
    setCopyState('idle');
  }, [currentCanvasFileIndex, canvasFiles, canvasContent, customUIContent, selectedEntryId]);

  // A hidden panel is not being read: the next output shows when it reopens,
  // instead of an older entry the user had paged back to (issue #1297).
  useEffect(() => {
    if (!isOpen && followLatestCanvas) followLatestCanvas();
  }, [isOpen, followLatestCanvas]);

  // Clear a pending feedback timeout on unmount so the state update never
  // fires on a dead component.
  useEffect(() => () => {
    copyTokenRef.current += 1;
    if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
  }, []);

  // Notify parent component when width changes
  useEffect(() => {
    if (onWidthChange) {
      onWidthChange(isOpen ? width : 0);
    }
  }, [width, isOpen, onWidthChange]);

  // Publish the live canvas width as --atlas-canvas-width on <html>. The
  // feedback button is fixed to the viewport's right edge; on a short window
  // it docks into the composer band, and an open side-by-side canvas would put
  // that dock on top of the panel's corner. The dock reads this variable and
  // stays left of the panel instead. A stacked (top) or full-screen canvas
  // does not sit beside the chat, so it publishes 0.
  useEffect(() => {
    const root = document.documentElement;
    const sideBySide = isOpen && orientation !== 'top' && size !== 'full';
    root.style.setProperty('--atlas-canvas-width', `${sideBySide ? Math.round(width) : 0}px`);
    return () => root.style.removeProperty('--atlas-canvas-width');
  }, [isOpen, orientation, size, width]);

  useEffect(() => {
    const handleMouseMove = (e) => {
      if (!isResizing) return;
      let newWidth = window.innerWidth - e.clientX;
      newWidth = Math.max(MIN_WIDTH, Math.min(newWidth, window.innerWidth * 0.9));
      setWidth(newWidth);
    };
    const handleMouseUp = () => setIsResizing(false);
    if (isResizing) {
      document.addEventListener('mousemove', handleMouseMove);
      document.addEventListener('mouseup', handleMouseUp);
    }
    return () => {
      document.removeEventListener('mousemove', handleMouseMove);
      document.removeEventListener('mouseup', handleMouseUp);
    };
  }, [isResizing]);

  // Load current file content when canvas files or index changes
  useEffect(() => {
    // Paging through the history can start a new load before the previous one
    // finished; a late result must not replace the entry now selected.
    let cancelled = false;
    const setCurrentFileContent = (value) => { if (!cancelled) setCurrentFileContentState(value); };
    const setFileError = (value) => { if (!cancelled) setFileErrorState(value); };
    const setIsLoadingFile = (value) => { if (!cancelled) setIsLoadingFileState(value); };
    const loadCurrentFile = async () => {
      // A document or custom-UI entry has no file. Clear the loading flag
      // too: a fetch cancelled by switching away never reaches its finally.
      if (!canvasFiles || canvasFiles.length === 0) {
        setCurrentFileContent(null);
        setFileError(null);
        setIsLoadingFile(false);
        return;
      }

      const currentFile = canvasFiles[currentCanvasFileIndex];
      if (!currentFile) {
        setCurrentFileContent(null);
        setFileError(null);
        setIsLoadingFile(false);
        return;
      }

      setIsLoadingFile(true);
      setFileError(null);

      try {
        // Inline files (e.g., progress artifacts) are rendered from base64 content
        if (currentFile.isInline && currentFile.content_base64) {
          try {
            if (currentFile.type === 'image') {
              const byteCharacters = atob(currentFile.content_base64);
              const byteNumbers = new Array(byteCharacters.length);
              for (let i = 0; i < byteCharacters.length; i++) {
                byteNumbers[i] = byteCharacters.charCodeAt(i);
              }
              const byteArray = new Uint8Array(byteNumbers);
              const blob = new Blob([byteArray], { type: currentFile.mime_type || 'application/octet-stream' });
              const imageUrl = URL.createObjectURL(blob);
              setCurrentFileContent({ type: 'image', url: imageUrl, file: currentFile });
            } else if (currentFile.type === 'pdf') {
              const byteCharacters = atob(currentFile.content_base64);
              const byteNumbers = new Array(byteCharacters.length);
              for (let i = 0; i < byteCharacters.length; i++) {
                byteNumbers[i] = byteCharacters.charCodeAt(i);
              }
              const byteArray = new Uint8Array(byteNumbers);
              const blob = new Blob([byteArray], { type: currentFile.mime_type || 'application/pdf' });
              const pdfUrl = URL.createObjectURL(blob);
              setCurrentFileContent({ type: 'pdf', url: pdfUrl, file: currentFile });
            } else {
              const decoded = atob(currentFile.content_base64);
              setCurrentFileContent({ type: currentFile.type, content: decoded, file: currentFile });
            }
          } catch (error) {
            console.error('Error decoding inline canvas file:', error);
            setFileError('Failed to decode inline file content');
            setCurrentFileContent(null);
          } finally {
            setIsLoadingFile(false);
          }
          return;
        }

        // Handle iframe artifacts (from display config with URL)
        if (currentFile.type === 'iframe' && currentFile.url) {
          setCurrentFileContent({ 
            type: 'iframe', 
            url: currentFile.url, 
            file: currentFile,
            sandbox: currentFile.sandbox || DEFAULT_IFRAME_SANDBOX
          });
          setIsLoadingFile(false);
          return;
        }

        // Fetch file content using tokenized URL (bypasses nginx auth_request)
        if (!currentFile.download_url) {
          throw new Error('File download URL is not available');
        }
        const response = await fetch(currentFile.download_url, {
          method: 'GET',
          credentials: 'include'
        });

        if (!response.ok) {
          throw new Error(`Failed to fetch file: ${response.statusText}`);
        }

        // Handle different file types
        if (currentFile.type === 'image') {
          const blob = await response.blob();
          const imageUrl = URL.createObjectURL(blob);
          setCurrentFileContent({ type: 'image', url: imageUrl, file: currentFile });
        } else if (currentFile.type === 'pdf') {
          const blob = await response.blob();
          const pdfUrl = URL.createObjectURL(blob);
          setCurrentFileContent({ type: 'pdf', url: pdfUrl, file: currentFile });
        } else {
          // Text-based files (HTML, text, code, etc.)
          const text = await response.text();
          setCurrentFileContent({ type: currentFile.type, content: text, file: currentFile });
        }
      } catch (error) {
        console.error('Error loading file:', error);
        setFileError(error.message);
        setCurrentFileContent(null);
      } finally {
        setIsLoadingFile(false);
      }
    };

    loadCurrentFile();
    return () => { cancelled = true; };
  }, [canvasFiles, currentCanvasFileIndex]);

  // Release the object URL of a file view that is no longer shown.
  useEffect(() => () => {
    const url = currentFileContent?.url;
    if (typeof url === 'string' && url.startsWith('blob:') && typeof URL.revokeObjectURL === 'function') {
      URL.revokeObjectURL(url);
    }
  }, [currentFileContent]);

  // Navigation functions
  const navigateToFile = (index) => {
    if (index >= 0 && index < canvasFiles.length) {
      setCurrentCanvasFileIndex(index);
    }
  };

  const goToPrevious = () => {
    navigateToFile(currentCanvasFileIndex - 1);
  };

  const goToNext = () => {
    navigateToFile(currentCanvasFileIndex + 1);
  };

  const handleDownload = () => {
    const currentFile = canvasFiles[currentCanvasFileIndex];
    if (canDownloadFile(currentFile) && downloadFile) {
      downloadFile(currentFile.filename, currentFile.s3_key);
    }
  };

  // File types that have no text representation to put on the clipboard.
  const isTextualCanvasFile = (fileContent) =>
    Boolean(fileContent) && !['image', 'pdf', 'iframe'].includes(fileContent.type);

  // What the Copy button would copy, mirroring renderContent()'s display
  // priority: the current canvas file, then inline custom UI, then a custom-UI
  // error message, then legacy canvas content. Null when nothing
  // clipboard-worthy is displayed. Deriving both the text and the enabled
  // state from this one decision keeps Copy from grabbing content that is not
  // on screen (e.g. stale canvasContent hidden behind an error).
  // Empty or missing text counts as nothing to copy, so the button is
  // disabled rather than copying "undefined" and reporting success.
  const textOrNull = (value) =>
    value === null || value === undefined || value === '' ? null : String(value);

  const getCanvasTextToCopy = () => {
    if (canvasFiles && canvasFiles.length > 0) {
      if (isTextualCanvasFile(currentFileContent)) {
        return textOrNull(currentFileContent.content);
      }
      return null;
    }
    if (customUIContent && customUIContent.type === 'html_injection') {
      return textOrNull(customUIContent.content);
    }
    if (customUIContent && customUIContent.type === 'error') {
      return textOrNull(customUIContent.content);
    }
    if (canvasContent) {
      return textOrNull(processCanvasContent(canvasContent));
    }
    return null;
  };

  const canCopyCanvasContent = () => !isLoadingFile && getCanvasTextToCopy() !== null;

  // Copy the displayed canvas text and flash visible feedback on the header
  // button — green check on success, red cross on failure (#1151).
  const handleCopyCanvasContent = async () => {
    if (isLoadingFile) return;
    const text = getCanvasTextToCopy();
    if (text === null) return;

    const token = copyTokenRef.current;
    const succeeded = await copyTextToClipboard(text);
    // Content changed or the panel unmounted while the write was pending.
    if (token !== copyTokenRef.current) return;
    setCopyState(succeeded ? 'copied' : 'failed');
    if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    copyTimerRef.current = setTimeout(() => setCopyState('idle'), 2000);
  };

  const copyButtonLabel =
    copyState === 'copied'
      ? 'Copied to clipboard'
      : copyState === 'failed'
        ? 'Copy failed'
        : 'Copy canvas content to clipboard';

  const getFileIcon = (fileType) => {
    switch (fileType) {
      case 'image': return <Image className="w-4 h-4" />;
      case 'pdf': return <File className="w-4 h-4" />;
      case 'html': return <Code className="w-4 h-4" />;
      case 'iframe': return <Code className="w-4 h-4" />;
      default: return <FileText className="w-4 h-4" />;
    }
  };

  const renderContent = () => {
    // Priority: Canvas files > Custom UI content > Canvas content > Empty state
    if (canvasFiles && canvasFiles.length > 0) {
      if (isLoadingFile) {
        return (
          <div className="flex items-center justify-center h-full text-gray-400">
            <p>Loading file...</p>
          </div>
        );
      }

      if (fileError) {
        return (
          <div className="p-4">
            <div className="atlas-fg-danger text-center">
              Error loading file: {fileError}
            </div>
          </div>
        );
      }

      if (!currentFileContent) {
        return (
          <div className="flex items-center justify-center h-full text-gray-400">
            <p>No file content available</p>
          </div>
        );
      }

      // Render based on file type
      switch (currentFileContent.type) {
        case 'image':
          return (
            <div className="p-4 flex items-center justify-center min-h-full">
              <img
                src={currentFileContent.url}
                alt={currentFileContent.file.filename}
                className="w-full h-auto rounded-lg shadow-lg"
              />
            </div>
          );

        case 'pdf':
          return (
            <div className="p-4 h-full">
              <iframe
                src={currentFileContent.url}
                className="w-full h-full border-0 rounded-lg"
                title={currentFileContent.file.filename}
              />
            </div>
          );

        case 'iframe':
          return (
            <div className="p-4 h-full">
              <iframe
                src={currentFileContent.url}
                className="w-full h-full border-0 rounded-lg"
                title={currentFileContent.file.filename || 'Embedded Content'}
                sandbox={currentFileContent.sandbox}
              />
            </div>
          );

        case 'html':
          return (
            <div className="p-4">
              <div 
                className="prose prose-invert max-w-none"
                dangerouslySetInnerHTML={{ __html: DOMPurify.sanitize(currentFileContent.content, IFRAME_SANITIZE_CONFIG) }}
              />
            </div>
          );

        default: // text, code, etc.
          try {
            // Try to parse as markdown first
            const sanitizedHtml = renderSanitizedMarkdownWithMath(currentFileContent.content, {
              sanitizeConfig: MARKDOWN_SANITIZE_CONFIG,
            });
            
            return (
              <div 
                className="prose prose-invert max-w-none p-4 canvas-markdown"
                dangerouslySetInnerHTML={{ __html: sanitizedHtml }}
              />
            );
          } catch {
            // Fallback to plain text with syntax highlighting for code files
            const fileExt = currentFileContent.file.filename.split('.').pop().toLowerCase();
            const isCodeFile = ['js', 'py', 'java', 'cpp', 'ts', 'jsx', 'tsx', 'css', 'html', 'json', 'sql'].includes(fileExt);
            
            return (
              <div className="p-4">
                <pre className={`whitespace-pre-wrap text-sm ${isCodeFile ? 'bg-gray-900 p-4 rounded-lg overflow-x-auto' : ''}`}>
                  <code className="text-gray-200">{currentFileContent.content}</code>
                </pre>
              </div>
            );
          }
      }
    }

    // Fallback to legacy custom UI content
    if (customUIContent && customUIContent.type === 'html_injection') {
      return (
        <div className="p-4">
          <div className="mb-4 text-sm text-gray-400 border-b border-gray-700 pb-2">
            Custom UI from {customUIContent.serverName} - {customUIContent.toolName}
          </div>
          <div 
            className="prose prose-invert max-w-none"
            dangerouslySetInnerHTML={{ __html: DOMPurify.sanitize(customUIContent.content, IFRAME_SANITIZE_CONFIG) }}
          />
        </div>
      )
    }
    
    if (customUIContent && customUIContent.type === 'error') {
      return (
        <div className="p-4">
          <div className="atlas-fg-danger text-center">
            {customUIContent.content}
          </div>
        </div>
      )
    }

    // Fallback to legacy canvas content
    if (canvasContent) {
      const content = processCanvasContent(canvasContent)

      try {
        const sanitizedHtml = renderSanitizedMarkdownWithMath(content, {
          sanitizeConfig: MARKDOWN_SANITIZE_CONFIG,
        })

        return (
          <div 
            className="prose prose-invert max-w-none p-4 canvas-markdown"
            dangerouslySetInnerHTML={{ __html: sanitizedHtml }}
          />
        )
      } catch (error) {
        console.error('Error parsing canvas markdown content:', error)
        return (
          <div className="p-4 text-gray-200">
            <pre className="whitespace-pre-wrap">{content}</pre>
          </div>
        )
      }
    }

    // Empty state
    return (
      <div className="flex items-center justify-center h-full text-gray-400 text-center p-8">
        <p>Canvas content will appear here when tools generate files, visualizations, or when the AI uses the canvas tool.</p>
      </div>
    )
  }

  const isStacked = orientation === 'top';
  const isFullSize = size === 'full';
  // The drag handle only makes sense for a side-by-side canvas that isn't already full screen
  const showResizeHandle = !isMobile && !isStacked && !isFullSize;

  const panelStyle = isStacked
    ? {
        width: '100%',
        minWidth: 0,
        maxWidth: '100%',
        height: isFullSize ? '100%' : '50%',
        flexShrink: 0,
        boxSizing: 'border-box',
      }
    : {
        width: isFullSize ? '100%' : `${width}px`,
        minWidth: isFullSize ? '100%' : `${MIN_WIDTH}px`,
        maxWidth: isFullSize ? '100%' : `${window.innerWidth * 0.9}px`,
        boxSizing: 'border-box',
      };

  return (
    <aside
      className={`bg-gray-800 ${isStacked ? 'border-b' : 'border-l'} border-gray-700 transform transition-all duration-300 ease-in-out ${isOpen ? 'flex flex-col' : 'hidden'}`}
      style={panelStyle}
      data-testid="canvas-panel"
      data-canvas-size={size}
      data-canvas-orientation={orientation}
    >
      {/* Draggable Divider */}
      {showResizeHandle && (
        <div
          style={{
            position: 'absolute',
            left: '-6px',
            top: 0,
            width: '12px',
            height: '100%',
            cursor: 'ew-resize',
            zIndex: 40,
          }}
          onMouseDown={() => setIsResizing(true)}
        >
          <div
            style={{
              width: '4px',
              height: '100%',
              margin: '0 auto',
              background: '#444',
              borderRadius: '2px',
              opacity: isResizing ? 0.8 : 0.5,
              transition: 'opacity 0.2s',
            }}
          />
        </div>
      )}
      {/* Header */}
      <div className="border-b border-gray-700 bg-gray-900">
        <div className="flex items-center justify-between gap-2 p-4">
          <div className="flex items-center gap-2 min-w-0 flex-wrap">
            <h2 className="text-lg font-semibold text-gray-100">Canvas</h2>
            {/* Conversation-wide history (issue #1297): page through every
                output the canvas has shown. Display only -- it sends nothing
                and changes nothing the model sees. The counter doubles as a
                selector: a native <select> sits over it, so the list works
                with keyboard, screen readers and touch alike. */}
            {historyCount > 1 && (
              <div className="flex items-center gap-1" data-testid="canvas-history-nav">
                <button
                  onClick={() => stepCanvasEntry && stepCanvasEntry(-1)}
                  disabled={historyIndex <= 0}
                  className="p-1.5 rounded bg-gray-700 hover:bg-gray-600 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                  title="Previous canvas item"
                  aria-label="Previous canvas item"
                  data-testid="canvas-history-prev"
                >
                  <ChevronLeft className="w-4 h-4" />
                </button>
                <div className="relative">
                  <span
                    className="block text-xs text-gray-300 bg-gray-700 hover:bg-gray-600 px-2 py-1 rounded tabular-nums whitespace-nowrap"
                    data-testid="canvas-history-counter"
                    aria-hidden="true"
                  >
                    {historyIndex + 1} / {historyCount}
                  </span>
                  <select
                    value={selectedEntryId ?? ''}
                    onChange={(e) => selectCanvasEntry && selectCanvasEntry(e.target.value)}
                    className="absolute inset-0 w-full h-full opacity-0 cursor-pointer"
                    title="Choose a canvas item"
                    aria-label={`Canvas item ${historyIndex + 1} of ${historyCount}`}
                    data-testid="canvas-history-select"
                  >
                    {historyEntries.map((item, i) => (
                      <option key={item.id} value={item.id}>
                        {`${i + 1}. ${canvasEntryLabel(item)}`}
                      </option>
                    ))}
                  </select>
                </div>
                <button
                  onClick={() => stepCanvasEntry && stepCanvasEntry(1)}
                  disabled={historyIndex >= historyCount - 1}
                  className="p-1.5 rounded bg-gray-700 hover:bg-gray-600 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                  title="Next canvas item"
                  aria-label="Next canvas item"
                  data-testid="canvas-history-next"
                >
                  <ChevronRight className="w-4 h-4" />
                </button>
              </div>
            )}
            {/* Copy the currently displayed content to the clipboard with
                visible feedback; disabled for image/PDF/iframe content, which
                has no text representation to copy (#1151). */}
            <button
              onClick={handleCopyCanvasContent}
              disabled={!canCopyCanvasContent()}
              className={`p-2 rounded-lg transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${
                copyState === 'copied'
                  ? 'bg-green-700 hover:bg-green-800 text-white'
                  : copyState === 'failed'
                    ? 'bg-red-600 hover:bg-red-700 text-white'
                    : 'bg-gray-700 hover:bg-gray-600'
              }`}
              title={copyButtonLabel}
              aria-label={copyButtonLabel}
              data-testid="canvas-copy-button"
            >
              {copyState === 'copied' ? (
                <Check className="w-4 h-4" />
              ) : copyState === 'failed' ? (
                <X className="w-4 h-4" />
              ) : (
                <Copy className="w-4 h-4" />
              )}
            </button>
            {/* Announce the outcome to screen readers; the icon and colour
                alone are not perceivable to everyone. */}
            <span role="status" className="sr-only" data-testid="canvas-copy-status">
              {copyState === 'copied' ? 'Copied to clipboard' : copyState === 'failed' ? 'Copy failed' : ''}
            </span>
          </div>
          <div className="flex items-center gap-2">
            {!orientationLocked && (
            <button
              onClick={onToggleOrientation}
              className="p-2 rounded-lg bg-gray-700 hover:bg-gray-600 transition-colors"
              title={isStacked ? 'Move canvas beside the chat' : 'Move canvas above the chat'}
              aria-label={isStacked ? 'Move canvas beside the chat' : 'Move canvas above the chat'}
              data-testid="canvas-orientation-toggle"
            >
              {isStacked ? <PanelRight className="w-5 h-5" /> : <PanelTop className="w-5 h-5" />}
            </button>
            )}
            <button
              onClick={onToggleSize}
              className="p-2 rounded-lg bg-gray-700 hover:bg-gray-600 transition-colors"
              title={isFullSize ? 'Shrink canvas to half the screen' : 'Expand canvas to the full screen'}
              aria-label={isFullSize ? 'Shrink canvas to half the screen' : 'Expand canvas to the full screen'}
              data-testid="canvas-size-toggle"
            >
              {isFullSize ? <Minimize2 className="w-5 h-5" /> : <Maximize2 className="w-5 h-5" />}
            </button>
            <button
              onClick={onClose}
              className="p-2 rounded-lg bg-gray-700 hover:bg-gray-600 transition-colors"
              title="Hide canvas"
              aria-label="Hide canvas"
            >
              <X className="w-5 h-5" />
            </button>
          </div>
        </div>
        
        {/* File navigation */}
        {canvasFiles && canvasFiles.length > 0 && (
          <div className="px-4 pb-4">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2 text-sm text-gray-400">
                {getFileIcon(canvasFiles[currentCanvasFileIndex]?.type)}
                <span className="truncate">
                  {canvasFiles[currentCanvasFileIndex]?.filename || 'Unknown file'}
                </span>
                {canvasFiles.length > 1 && (
                  <span className="text-xs bg-gray-700 px-2 py-1 rounded">
                    {currentCanvasFileIndex + 1} of {canvasFiles.length}
                  </span>
                )}
              </div>
              
              <div className="flex items-center gap-1">
                {/* Download button */}
                <button
                  onClick={handleDownload}
                  className="p-1.5 rounded bg-gray-700 hover:bg-gray-600 transition-colors"
                  title="Download file"
                >
                  <Download className="w-4 h-4" />
                </button>
                
                {/* Navigation buttons (only show if multiple files) */}
                {canvasFiles.length > 1 && (
                  <>
                    <button
                      onClick={goToPrevious}
                      disabled={currentCanvasFileIndex === 0}
                      className="p-1.5 rounded bg-gray-700 hover:bg-gray-600 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                      title="Previous file"
                    >
                      <ChevronLeft className="w-4 h-4" />
                    </button>
                    <button
                      onClick={goToNext}
                      disabled={currentCanvasFileIndex === canvasFiles.length - 1}
                      className="p-1.5 rounded bg-gray-700 hover:bg-gray-600 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                      title="Next file"
                    >
                      <ChevronRight className="w-4 h-4" />
                    </button>
                  </>
                )}
              </div>
            </div>
          </div>
        )}
      </div>
      {/* Content */}
      <div ref={contentRef} className="flex-1 overflow-y-auto custom-scrollbar">
        {renderContent()}
      </div>
    </aside>
  );
};

export default CanvasPanel;