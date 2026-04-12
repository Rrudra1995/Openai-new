import { useEffect, useRef, useState } from 'react'
import { io, type Socket } from 'socket.io-client'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Skeleton } from '@/components/ui/skeleton'
import { AlertCircle, CheckCircle, Clock, XCircle } from 'lucide-react'

interface WebhookSignal {
  id: number
  strategy_id: number
  strategy_name: string
  webhook_id: string
  symbol: string
  action: string
  position_size: number | null
  status: 'success' | 'error' | 'rejected'
  error_message: string | null
  created_at: string
  payload: string
}

interface WebhookSignalsResponse {
  status: string
  data: {
    signals: WebhookSignal[]
  }
}

export default function WebhookSignals() {
  const [signals, setSignals] = useState<WebhookSignal[]>([])
  const [isLoading, setIsLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const socketRef = useRef<Socket | null>(null)

  const fetchSignals = async () => {
    try {
      setIsLoading(true)
      const response = await fetch(`/strategy/api/webhook-signals?limit=20&_=${Date.now()}`, {
        cache: 'no-store',
        credentials: 'include',
        headers: {
          'Accept': 'application/json',
          'X-Requested-With': 'XMLHttpRequest',
        },
      })

      if (response.status === 401) {
        setError('Session expired')
        return
      }

      const data: WebhookSignalsResponse = await response.json()

      if (data.status === 'success') {
        setSignals(data.data.signals)
        setError(null)
      } else {
        setError('Failed to fetch signals')
      }
    } catch (err) {
      setError('Failed to fetch webhook signals')
    } finally {
      setIsLoading(false)
    }
  }

  useEffect(() => {
    fetchSignals()
    // Refresh every 30 seconds
    const interval = setInterval(fetchSignals, 30000)
    return () => clearInterval(interval)
  }, [])

  useEffect(() => {
    if (socketRef.current) return

    const protocol = window.location.protocol
    const host = window.location.hostname
    const port = window.location.port
    const socketUrl = `${protocol}//${host}${port ? `:${port}` : ''}`
    socketRef.current = io(socketUrl, {
      transports: ['polling'],
      upgrade: false,
    })

    const socket = socketRef.current
    socket.on('webhook_signal_event', fetchSignals)

    return () => {
      socket.off('webhook_signal_event', fetchSignals)
      socket.disconnect()
    }
  }, [])

  const getStatusIcon = (status: string) => {
    switch (status) {
      case 'success':
        return <CheckCircle className="h-4 w-4 text-green-500" />
      case 'error':
        return <XCircle className="h-4 w-4 text-red-500" />
      case 'rejected':
        return <AlertCircle className="h-4 w-4 text-yellow-500" />
      default:
        return <Clock className="h-4 w-4 text-gray-500" />
    }
  }

  const getStatusBadgeVariant = (status: string) => {
    switch (status) {
      case 'success':
        return 'default'
      case 'error':
        return 'destructive'
      case 'rejected':
        return 'secondary'
      default:
        return 'outline'
    }
  }

  const formatTime = (timestamp: string) => {
    const date = new Date(timestamp)
    const now = new Date()
    const diffMs = now.getTime() - date.getTime()
    const diffMins = Math.floor(diffMs / 60000)

    if (diffMins < 1) return 'Just now'
    if (diffMins < 60) return `${diffMins}m ago`

    const diffHours = Math.floor(diffMins / 60)
    if (diffHours < 24) return `${diffHours}h ago`

    return date.toLocaleDateString()
  }

  if (isLoading) {
    return (
      <Card>
        <CardHeader>
          <CardTitle>Webhook Signals</CardTitle>
          <CardDescription>Recent webhook triggers and their status</CardDescription>
        </CardHeader>
        <CardContent>
          <div className="space-y-3">
            {Array.from({ length: 5 }).map((_, i) => (
              <div key={i} className="flex items-center space-x-3">
                <Skeleton className="h-4 w-4 rounded-full" />
                <div className="flex-1 space-y-1">
                  <Skeleton className="h-4 w-3/4" />
                  <Skeleton className="h-3 w-1/2" />
                </div>
                <Skeleton className="h-6 w-16" />
              </div>
            ))}
          </div>
        </CardContent>
      </Card>
    )
  }

  if (error) {
    return (
      <Card>
        <CardHeader>
          <CardTitle>Webhook Signals</CardTitle>
          <CardDescription>Recent webhook triggers and their status</CardDescription>
        </CardHeader>
        <CardContent>
          <div className="flex items-center space-x-2 text-destructive">
            <AlertCircle className="h-4 w-4" />
            <span className="text-sm">{error}</span>
          </div>
        </CardContent>
      </Card>
    )
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Webhook Signals</CardTitle>
        <CardDescription>Recent webhook triggers and their status</CardDescription>
      </CardHeader>
      <CardContent>
        {signals.length === 0 ? (
          <div className="text-center py-6 text-muted-foreground">
            <Clock className="h-8 w-8 mx-auto mb-2 opacity-50" />
            <p>No webhook signals yet</p>
            <p className="text-sm">Signals will appear here when webhooks are triggered</p>
          </div>
        ) : (
          <ScrollArea className="h-80">
            <div className="space-y-3">
              {signals.map((signal) => (
                <div key={signal.id} className="flex items-start space-x-3 p-3 rounded-lg border bg-muted/30">
                  <div className="mt-0.5">
                    {getStatusIcon(signal.status)}
                  </div>
                  <div className="flex-1 min-w-0">
                    <div className="flex items-center justify-between">
                      <p className="font-medium text-sm truncate">
                        {signal.strategy_name}
                      </p>
                      <Badge variant={getStatusBadgeVariant(signal.status)} className="text-xs">
                        {signal.status}
                      </Badge>
                    </div>
                    <p className="text-sm text-muted-foreground">
                      {signal.symbol} • {signal.action}
                      {signal.position_size !== null && ` • Qty: ${signal.position_size}`}
                    </p>
                    {signal.error_message && (
                      <p className="text-xs text-destructive mt-1">
                        {signal.error_message}
                      </p>
                    )}
                    <p className="text-xs text-muted-foreground mt-1">
                      {formatTime(signal.created_at)}
                    </p>
                  </div>
                </div>
              ))}
            </div>
          </ScrollArea>
        )}
      </CardContent>
    </Card>
  )
}