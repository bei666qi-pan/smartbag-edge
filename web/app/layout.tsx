import type { Metadata, Viewport } from 'next'
import './globals.css'

export const metadata: Metadata = {
  title: 'Smart Schoolbag V5.0 - Digital Twin Dashboard',
  description: 'Smart Schoolbag Digital Twin Dashboard - IoT sensor monitoring, vision, location tracking, and interaction hub.',
  icons: {
    icon: [{ url: '/icon.svg', type: 'image/svg+xml' }],
  },
}

export const viewport: Viewport = {
  themeColor: '#f8fafc',
  userScalable: true,
}

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode
}>) {
  return (
    <html lang="zh-CN">
      <body className="font-sans antialiased">
        <script
          dangerouslySetInnerHTML={{
            __html: `
              window._AMapSecurityConfig = {
                securityJsCode: "${process.env.NEXT_PUBLIC_AMAP_SECURITY_CODE || ''}",
              };
            `,
          }}
        />
        {children}
      </body>
    </html>
  )
}
