import { useEffect } from 'react'
import { useNavigate } from 'react-router-dom'
import { ExternalLink } from 'lucide-react'
import AdminModal from '../AdminModal'
import { createPortal } from 'react-dom'
import Notifications from '../Notifications'
import BannerMessagesCard from './BannerMessagesCard'
import MCPConfigurationCard from './MCPConfigurationCard'
import FeedbackViewerCard from './FeedbackViewerCard'
import useAdminConfigActions from '../../hooks/useAdminConfigActions'

/**
 * The most-used admin controls, embedded as the "Admin" tab of the combined
 * Tools and Settings panel (issue #836).
 *
 * These are the same fully-featured cards the admin dashboard renders -- MCP
 * configuration and controls, banner messages, and feedback -- not read-only
 * summaries. Everything else still lives on the full dashboard, linked below.
 */
const AdminQuickPanel = ({ isOpen, onNavigate }) => {
  const navigate = useNavigate()
  const {
    notifications,
    addNotification,
    removeNotification,
    systemStatus,
    loadSystemStatus,
    modalOpen,
    modalData,
    openModal,
    closeModal,
    saveConfig,
    downloadLogs,
  } = useAdminConfigActions()

  useEffect(() => {
    if (isOpen) loadSystemStatus()
  }, [isOpen, loadSystemStatus])

  // Navigation unmounts the panel, so it waits until the host has actually
  // closed -- otherwise staged tool selections are dropped without the
  // save/discard prompt the X and backdrop raise. With no host to ask (the
  // full dashboard renders these cards too), navigate straight away.
  const goToDashboard = () => {
    if (onNavigate) {
      onNavigate(() => navigate('/admin'))
      return
    }
    navigate('/admin')
  }

  return (
    <div className="space-y-4">
      <div className="flex items-start justify-between gap-4">
        <div>
          <h3 className="text-gray-50 font-medium">Admin Quick Controls</h3>
          <p className="text-sm text-gray-400 mt-1">
            The most-used admin tools. Logs, telemetry, config viewer, and the rest
            live on the full dashboard.
          </p>
        </div>
        <button
          onClick={goToDashboard}
          className="flex items-center gap-2 px-3 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 transition-colors text-sm font-medium flex-shrink-0 text-white"
        >
          <ExternalLink className="w-4 h-4" />
          Full Admin Page
        </button>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {/* The cards paint bg-gray-800, same as the panel, so ring them to keep
            each one readable as a distinct card inside the modal. */}
        <div className="rounded-lg ring-1 ring-gray-700">
          <MCPConfigurationCard
            openModal={openModal}
            addNotification={addNotification}
            systemStatus={systemStatus}
          />
        </div>
        <div className="rounded-lg ring-1 ring-gray-700">
          <BannerMessagesCard
            openModal={openModal}
            addNotification={addNotification}
          />
        </div>
        <div className="rounded-lg ring-1 ring-gray-700">
          <FeedbackViewerCard
            openModal={openModal}
            addNotification={addNotification}
          />
        </div>
      </div>

      {modalOpen && (
        <AdminModal
          data={modalData}
          onClose={closeModal}
          onSave={saveConfig}
          onDownload={downloadLogs}
          addNotification={addNotification}
        />
      )}

      {/* Portal outside the hidden tabpanel, but inside the app viewport
          so notifications follow keyboard panning on narrow touch screens. */}
      {createPortal(
        <Notifications notifications={notifications} removeNotification={removeNotification} />,
        document.getElementById('root') ?? document.body
      )}
    </div>
  )
}

export default AdminQuickPanel
