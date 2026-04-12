import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Check, ChevronsUpDown } from 'lucide-react'
import { useSupportedExchanges } from '@/hooks/useSupportedExchanges'
import { gexApi, type GEXDataResponse } from '@/api/gex'
import { Card, CardContent } from '@/components/ui/card'
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { showToast } from '@/utils/toast'

// FNO_EXCHANGES and DEFAULT_UNDERLYINGS are now provided by useSupportedExchanges() hook

const AUTO_REFRESH_INTERVAL = 30000

function convertExpiryForAPI(expiry: string): string {
  if (!expiry) return ''
  const parts = expiry.split('-')
  if (parts.length === 3) {
    return `${parts[0]}${parts[1].toUpperCase()}${parts[2].slice(-2)}`
  }
  return expiry.replace(/-/g, '').toUpperCase()
}

function formatNumber(num: number): string {
  if (num >= 10000000) return `${(num / 10000000).toFixed(1)}Cr`
  if (num >= 100000) return `${(num / 100000).toFixed(1)}L`
  if (num >= 1000) return `${(num / 1000).toFixed(1)}K`
  return num.toFixed(0)
}

export default function GEXDashboard() {
  const { fnoExchanges, defaultFnoExchange, defaultUnderlyings } = useSupportedExchanges()

  const [selectedExchange, setSelectedExchange] = useState(defaultFnoExchange)
  const [underlyings, setUnderlyings] = useState<string[]>(defaultUnderlyings[defaultFnoExchange] || [])
  const [underlyingOpen, setUnderlyingOpen] = useState(false)
  const [selectedUnderlying, setSelectedUnderlying] = useState(defaultUnderlyings[defaultFnoExchange]?.[0] || '')
  const [expiries, setExpiries] = useState<string[]>([])
  const [selectedExpiry, setSelectedExpiry] = useState('')
  const [gexData, setGexData] = useState<GEXDataResponse | null>(null)
  const [isLoading, setIsLoading] = useState(false)
  const [autoRefresh, setAutoRefresh] = useState(false)
  const requestIdRef = useRef(0)
  const intervalRef = useRef<ReturnType<typeof setInterval> | null>(null)

  // Re-sync exchange when broker capabilities load asynchronously
  useEffect(() => {
    setSelectedExchange((prev) =>
      prev && fnoExchanges.some((ex) => ex.value === prev) ? prev : defaultFnoExchange
    )
  }, [defaultFnoExchange, fnoExchanges])

  // Fetch underlyings when exchange changes
  useEffect(() => {
    const defaults = defaultUnderlyings[selectedExchange] || []
    setUnderlyings(defaults)
    setSelectedUnderlying(defaults[0] || '')
    setExpiries([])
    setSelectedExpiry('')
    setGexData(null)

    let cancelled = false
    const fetchUnderlyings = async () => {
      try {
        const response = await gexApi.getUnderlyings(selectedExchange)
        if (cancelled) return
        if (response.status === 'success' && response.underlyings.length > 0) {
          setUnderlyings(response.underlyings)
          if (!response.underlyings.includes(defaults[0])) {
            setSelectedUnderlying(response.underlyings[0])
          }
        }
      } catch {
        // Keep defaults
      }
    }
    fetchUnderlyings()
    return () => {
      cancelled = true
    }
  }, [selectedExchange])

  // Fetch expiries when underlying changes
  useEffect(() => {
    if (!selectedUnderlying) return
    setExpiries([])
    setSelectedExpiry('')
    setGexData(null)

    let cancelled = false
    const fetchExpiries = async () => {
      try {
        const response = await gexApi.getExpiries(selectedExchange, selectedUnderlying)
        if (cancelled) return
        if (response.status === 'success' && response.expiries.length > 0) {
          setExpiries(response.expiries)
          setSelectedExpiry(response.expiries[0])
        } else {
          setExpiries([])
          setSelectedExpiry('')
        }
      } catch {
        if (cancelled) return
        setExpiries([])
        setSelectedExpiry('')
      }
    }
    fetchExpiries()
    return () => {
      cancelled = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedUnderlying])

  // Fetch GEX data
  const fetchGEXData = useCallback(async () => {
    if (!selectedExpiry) return
    const requestId = ++requestIdRef.current
    setIsLoading(true)
    try {
      const expiryForAPI = convertExpiryForAPI(selectedExpiry)
      const response = await gexApi.getGEXData({
        underlying: selectedUnderlying,
        exchange: selectedExchange,
        expiry_date: expiryForAPI,
      })
      if (requestIdRef.current !== requestId) return
      if (response.status === 'success') {
        setGexData(response)
      } else {
        showToast.error(response.message || 'Failed to fetch GEX data')
      }
    } catch {
      if (requestIdRef.current !== requestId) return
      showToast.error('Failed to fetch GEX data')
    } finally {
      if (requestIdRef.current === requestId) setIsLoading(false)
    }
  }, [selectedUnderlying, selectedExpiry, selectedExchange])

  useEffect(() => {
    if (selectedExpiry) {
      fetchGEXData()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedExpiry])

  // Auto-refresh
  useEffect(() => {
    if (autoRefresh && selectedExpiry) {
      intervalRef.current = setInterval(fetchGEXData, AUTO_REFRESH_INTERVAL)
    }
    return () => {
      if (intervalRef.current) {
        clearInterval(intervalRef.current)
        intervalRef.current = null
      }
    }
  }, [autoRefresh, fetchGEXData, selectedExpiry])

  // Theme colors for Plotly - removed (no longer used after Plotly code removal)

  // Plotly config - commented out
  // const plotConfig: Partial<PlotlyTypes.Config> = useMemo({...})
  
  // Build OI Walls chart - commented out
  // const oiWallsPlot = useMemo(({...}))
  
  // Build Net GEX chart - commented out
  // const netGexPlot = useMemo(({...}))

  // Find top GEX strikes
  const topStrikes = useMemo(() => {
    if (!gexData?.chain) return { topCallOI: [], topPutOI: [], topNetGex: [] }

    const chain = [...gexData.chain]
    const lotSize = gexData.lot_size || 1

    const topCallOI = [...chain]
      .sort((a, b) => b.ce_oi - a.ce_oi)
      .slice(0, 5)
      .map((item) => ({ strike: item.strike, value: Math.round(item.ce_oi / lotSize) }))

    const topPutOI = [...chain]
      .sort((a, b) => b.pe_oi - a.pe_oi)
      .slice(0, 5)
      .map((item) => ({ strike: item.strike, value: Math.round(item.pe_oi / lotSize) }))

    const topNetGex = [...chain]
      .sort((a, b) => Math.abs(b.net_gex) - Math.abs(a.net_gex))
      .slice(0, 5)
      .map((item) => ({ strike: item.strike, value: item.net_gex }))

    return { topCallOI, topPutOI, topNetGex }
  }, [gexData])

  return (
    <div className="py-6 space-y-4">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <h1 className="text-2xl font-bold">GEX Dashboard</h1>
        <div className="flex items-center gap-3 flex-wrap">
          {/* Exchange selector */}
          <Select value={selectedExchange} onValueChange={setSelectedExchange}>
            <SelectTrigger className="w-[100px]">
              <SelectValue placeholder="Exchange" />
            </SelectTrigger>
            <SelectContent>
              {fnoExchanges.map((ex) => (
                <SelectItem key={ex.value} value={ex.value}>
                  {ex.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>

          {/* Underlying selector */}
          <Popover open={underlyingOpen} onOpenChange={setUnderlyingOpen}>
            <PopoverTrigger asChild>
              <Button variant="outline" role="combobox" aria-expanded={underlyingOpen} className="w-[160px] justify-between">
                {selectedUnderlying || 'Underlying'}
                <ChevronsUpDown className="ml-2 h-4 w-4 shrink-0 opacity-50" />
              </Button>
            </PopoverTrigger>
            <PopoverContent className="w-48 p-0" align="start">
              <Command>
                <CommandInput placeholder="Search underlying..." />
                <CommandList>
                  <CommandEmpty>No underlying found</CommandEmpty>
                  <CommandGroup>
                    {underlyings.map((u) => (
                      <CommandItem
                        key={u}
                        value={u}
                        onSelect={() => {
                          setSelectedUnderlying(u)
                          setUnderlyingOpen(false)
                        }}
                      >
                        <Check className={`mr-2 h-4 w-4 ${selectedUnderlying === u ? 'opacity-100' : 'opacity-0'}`} />
                        {u}
                      </CommandItem>
                    ))}
                  </CommandGroup>
                </CommandList>
              </Command>
            </PopoverContent>
          </Popover>

          {/* Expiry selector */}
          <Select
            value={selectedExpiry}
            onValueChange={setSelectedExpiry}
            disabled={expiries.length === 0}
          >
            <SelectTrigger className="w-[160px]">
              <SelectValue placeholder="Expiry" />
            </SelectTrigger>
            <SelectContent>
              {expiries.map((e) => (
                <SelectItem key={e} value={e}>
                  {e}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>

          {/* Auto-refresh toggle */}
          <Button
            variant={autoRefresh ? 'default' : 'outline'}
            size="sm"
            onClick={() => setAutoRefresh(!autoRefresh)}
          >
            {autoRefresh ? 'Auto: ON' : 'Auto: OFF'}
          </Button>

          {/* Refresh */}
          <Button variant="outline" size="sm" onClick={fetchGEXData} disabled={isLoading}>
            {isLoading ? 'Loading...' : 'Refresh'}
          </Button>
        </div>
      </div>

      {/* Info badges */}
      {gexData && gexData.status === 'success' && (
        <div className="flex flex-wrap gap-2">
          <Badge variant="secondary" className="text-sm px-3 py-1">
            Spot: {gexData.spot_price?.toFixed(1)}
          </Badge>
          {gexData.futures_price && (
            <Badge variant="secondary" className="text-sm px-3 py-1">
              Futures: {gexData.futures_price.toFixed(1)}
            </Badge>
          )}
          <Badge variant="secondary" className="text-sm px-3 py-1">
            Lot Size: {gexData.lot_size}
          </Badge>
          <Badge variant="secondary" className="text-sm px-3 py-1">
            PCR: {gexData.pcr_oi?.toFixed(2)}
          </Badge>
          <Badge variant="secondary" className="text-sm px-3 py-1">
            ATM: {gexData.atm_strike}
          </Badge>
          <Badge variant="secondary" className="text-sm px-3 py-1">
            Net GEX: {formatNumber(gexData.total_net_gex || 0)}
          </Badge>
        </div>
      )}

      {/* Charts */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {/* OI Walls Chart */}
        <Card>
          <CardContent className="p-2 sm:p-4">
            {isLoading && !gexData ? (
              <div className="flex items-center justify-center h-[450px] text-muted-foreground">
                Loading GEX data...
              </div>
            ) : gexData?.chain && gexData.chain.length > 0 ? (
              <div className="flex items-center justify-center h-[450px] text-muted-foreground">
                <div className="text-center">
                  <p className="text-sm mb-2">OI Walls Chart</p>
                  <p className="text-xs">(Plotly charts coming soon)</p>
                </div>
              </div>
            ) : (
              <div className="flex items-center justify-center h-[450px] text-muted-foreground">
                {selectedExpiry
                  ? 'No OI data available'
                  : 'Select an underlying and expiry to view OI Walls'}
              </div>
            )}
          </CardContent>
        </Card>

        {/* Net GEX Chart */}
        <Card>
          <CardContent className="p-2 sm:p-4">
            {isLoading && !gexData ? (
              <div className="flex items-center justify-center h-[450px] text-muted-foreground">
                Loading GEX data...
              </div>
            ) : gexData?.chain && gexData.chain.length > 0 ? (
              <div className="flex items-center justify-center h-[450px] text-muted-foreground">
                <div className="text-center">
                  <p className="text-sm mb-2">Net GEX Chart</p>
                  <p className="text-xs">(Plotly charts coming soon)</p>
                </div>
              </div>
            ) : (
              <div className="flex items-center justify-center h-[450px] text-muted-foreground">
                {selectedExpiry
                  ? 'No GEX data available'
                  : 'Select an underlying and expiry to view Net GEX'}
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Top Strikes Tables */}
      {gexData?.chain && gexData.chain.length > 0 && (
        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          {/* Top Call OI */}
          <Card>
            <CardContent className="p-4">
              <h3 className="font-semibold mb-3 text-sm">Top Call OI (Resistance)</h3>
              <div className="space-y-1">
                {topStrikes.topCallOI.map((item, idx) => (
                  <div
                    key={item.strike}
                    className="flex justify-between text-sm py-1 border-b border-border/50 last:border-0"
                  >
                    <span className="text-muted-foreground">
                      {idx + 1}. {item.strike}
                    </span>
                    <span className="font-medium text-red-500">{formatNumber(item.value)}</span>
                  </div>
                ))}
              </div>
            </CardContent>
          </Card>

          {/* Top Put OI */}
          <Card>
            <CardContent className="p-4">
              <h3 className="font-semibold mb-3 text-sm">Top Put OI (Support)</h3>
              <div className="space-y-1">
                {topStrikes.topPutOI.map((item, idx) => (
                  <div
                    key={item.strike}
                    className="flex justify-between text-sm py-1 border-b border-border/50 last:border-0"
                  >
                    <span className="text-muted-foreground">
                      {idx + 1}. {item.strike}
                    </span>
                    <span className="font-medium text-green-500">{formatNumber(item.value)}</span>
                  </div>
                ))}
              </div>
            </CardContent>
          </Card>

          {/* Top Net GEX */}
          <Card>
            <CardContent className="p-4">
              <h3 className="font-semibold mb-3 text-sm">Top Net GEX Strikes</h3>
              <div className="space-y-1">
                {topStrikes.topNetGex.map((item, idx) => (
                  <div
                    key={item.strike}
                    className="flex justify-between text-sm py-1 border-b border-border/50 last:border-0"
                  >
                    <span className="text-muted-foreground">
                      {idx + 1}. {item.strike}
                    </span>
                    <span
                      className={`font-medium ${item.value >= 0 ? 'text-blue-500' : 'text-orange-500'}`}
                    >
                      {item.value >= 0 ? '+' : ''}
                      {formatNumber(item.value)}
                    </span>
                  </div>
                ))}
              </div>
            </CardContent>
          </Card>
        </div>
      )}

      {/* GEX Data Table */}
      {gexData?.chain && gexData.chain.length > 0 && (
        <Card>
          <CardContent className="p-4">
            <h3 className="font-semibold mb-3 text-sm">GEX Table</h3>
            <div className="overflow-x-auto max-h-[500px] overflow-y-auto">
              <table className="w-full text-sm">
                <thead className="sticky top-0 bg-background z-10">
                  <tr className="border-b border-border">
                    <th className="text-left py-2 px-3 font-medium text-muted-foreground">Strike</th>
                    <th className="text-right py-2 px-3 font-medium text-muted-foreground">Call GEX</th>
                    <th className="text-right py-2 px-3 font-medium text-muted-foreground">Put GEX</th>
                    <th className="text-right py-2 px-3 font-medium text-muted-foreground">Net GEX</th>
                  </tr>
                </thead>
                <tbody>
                  {gexData.chain.map((item) => {
                    const isATM = item.strike === gexData.atm_strike
                    return (
                      <tr
                        key={item.strike}
                        className={`border-b border-border/30 ${isATM ? 'bg-yellow-500/10 font-semibold' : 'hover:bg-muted/50'}`}
                      >
                        <td className="py-1.5 px-3">
                          {item.strike}
                          {isATM && (
                            <span className="ml-2 text-xs text-yellow-500">ATM</span>
                          )}
                        </td>
                        <td className="py-1.5 px-3 text-right text-red-500">
                          {item.ce_gex.toFixed(2)}
                        </td>
                        <td className="py-1.5 px-3 text-right text-green-500">
                          {item.pe_gex.toFixed(2)}
                        </td>
                        <td
                          className={`py-1.5 px-3 text-right font-medium ${item.net_gex >= 0 ? 'text-blue-500' : 'text-orange-500'}`}
                        >
                          {item.net_gex >= 0 ? '+' : ''}
                          {item.net_gex.toFixed(2)}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
                <tfoot className="sticky bottom-0 bg-background border-t-2 border-border">
                  <tr className="font-semibold">
                    <td className="py-2 px-3">Total</td>
                    <td className="py-2 px-3 text-right text-red-500">
                      {(gexData.total_ce_gex || 0).toFixed(2)}
                    </td>
                    <td className="py-2 px-3 text-right text-green-500">
                      {(gexData.total_pe_gex || 0).toFixed(2)}
                    </td>
                    <td
                      className={`py-2 px-3 text-right ${(gexData.total_net_gex || 0) >= 0 ? 'text-blue-500' : 'text-orange-500'}`}
                    >
                      {(gexData.total_net_gex || 0) >= 0 ? '+' : ''}
                      {(gexData.total_net_gex || 0).toFixed(2)}
                    </td>
                  </tr>
                </tfoot>
              </table>
            </div>
          </CardContent>
        </Card>
      )}
    </div>
  )
}
